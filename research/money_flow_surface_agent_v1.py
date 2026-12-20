"""Opt-in Surface receipt service. Native Windows, no market API/trading.
Password encrypted at rest with current-user Windows DPAPI.
"""
import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from money_flow_auth_v1 import scoped_mailbox
from money_flow_mailbox_v1 import SELECT
from money_flow_pull_v1 import pull_pending
from money_flow_relay_once_v1 import secure_password
from money_flow_windows_v1 import root_path, local_app

PROFILE="relay.profile.json"
STATUS="relay.status.json"
TASK="MoneyFlowResearch-Relay"
FIELDS=("URL","PUBLISHABLE_KEY","UID","EMAIL")


def dpapi(data, *, decrypt=False):
    if os.name!="nt":
        raise OSError("Windows DPAPI required")
    import ctypes as c
    from ctypes import wintypes as w
    class Blob(c.Structure):
        _fields_=[("cbData",w.DWORD),("pbData",c.POINTER(c.c_ubyte))]
    if not data or len(data)>65_536:
        raise ValueError("invalid DPAPI blob length")
    raw=(c.c_ubyte*len(data)).from_buffer_copy(data)
    inp=Blob(len(data),raw); out=Blob()
    crypt=c.WinDLL("crypt32",use_last_error=True)
    free=c.WinDLL("kernel32",use_last_error=True).LocalFree
    free.argtypes=[c.c_void_p];free.restype=c.c_void_p
    fn=crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    fn.argtypes=[c.POINTER(Blob),c.c_void_p,c.c_void_p,c.c_void_p,c.c_void_p,w.DWORD,c.POINTER(Blob)]
    fn.restype=w.BOOL
    try:
        # UI forbidden, current-user default. NEVER use LOCAL_MACHINE flag.
        if not fn(c.byref(inp),None,None,None,None,1,c.byref(out)):
            raise OSError("DPAPI operation failed")
        return c.string_at(out.pbData,out.cbData)
    finally:
        c.memset(raw,0,len(data))
        if out.pbData:
            c.memset(out.pbData,0,out.cbData)
            free(c.cast(out.pbData,c.c_void_p))


def atomic_json(path,data):
    fd,tmp=tempfile.mkstemp(prefix=".relay-",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump(data,f,ensure_ascii=True)
            f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)


@contextmanager
def exclusive(root):
    # OS-held byte lock releases on exit/crash; lock file itself stays.
    path=root/"relay.lock"
    if path.is_symlink():raise ValueError("invalid local lock")
    with path.open("a+b") as f:
        if f.seek(0,2)==0:
            f.write(b"0");f.flush()
        f.seek(0)
        if os.name=="nt":
            import msvcrt
            msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            yield
        finally:
            f.seek(0)
            if os.name=="nt":msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
            else:fcntl.flock(f.fileno(),fcntl.LOCK_UN)


def mailbox_factory(config,password):
    return lambda:scoped_mailbox(config["URL"],config["PUBLISHABLE_KEY"],
                                config["UID"],config["EMAIL"],lambda:password)


def configure(root, *, protect=dpapi, prompt=secure_password, make=mailbox_factory):
    local_app(root)
    config={k:os.environ["MONEY_FLOW_RELAY_"+k] for k in FIELDS}
    password=prompt()
    mb=make(config,password)()
    # Read-only connectivity and identity verification before persisting credential.
    status,rows=mb.call("GET",{"select":SELECT,"limit":"1"})
    mb._one(status,rows)
    encrypted=base64.b64encode(protect(password.encode("utf-8"))).decode("ascii")
    atomic_json(root/PROFILE,{**config,"protected":encrypted})


def load(root, *, unprotect=dpapi):
    path=root/PROFILE
    if path.is_symlink() or path.stat().st_size>100_000:
        raise ValueError("invalid local relay profile")
    cfg=json.loads(path.read_text(encoding="utf-8"))
    if set(cfg)!=set(FIELDS)|{"protected"}:
        raise ValueError("invalid relay profile fields")
    pw=unprotect(base64.b64decode(cfg.pop("protected"),validate=True),decrypt=True).decode("utf-8")
    if not pw:raise ValueError("empty relay credential")
    return cfg,pw


def heartbeat(root,state,*,count=0,delay=0):
    atomic_json(root/STATUS,{"state":state,"updated_at":datetime.now(timezone.utc).isoformat(),
                            "acknowledged_in_last_round":count,"next_check_seconds":delay})


def run_loop(root,factory,*,sleep=time.sleep,pull=pull_pending,rounds=None):
    mb=None;failures=0;completed=0
    while rounds is None or completed<rounds:
        try:
            if mb is None:mb=factory()
            result=pull(root,mb.fetch,mb.acknowledge,limit=20)
            failures=0
            delay=2 if result["status"]=="LIMIT" else 30
            heartbeat(root,"HEALTHY",count=result["acknowledged"],delay=delay)
        except Exception:
            # On uncertain refresh/connection state discard session, never reuse
            # a potentially rotated refresh token. Bounded retry (max 5 min).
            mb=None;failures=min(failures+1,5)
            delay=min(300,30*2**(failures-1))
            heartbeat(root,"RETRY_WAIT",delay=delay)
        completed+=1
        if rounds is None or completed<rounds:sleep(delay)



def run_with_collection(root, factory):
    """Opt-in local collector; relay failures and research failures are independent."""
    from datetime import timezone
    from money_flow_surface_collect_v1 import open_collector
    collector=provider=mb=None
    next_pull=0.0
    failures=0
    try:
        while True:
            now=time.monotonic()
            if now>=next_pull:
                try:
                    if mb is None:mb=factory()
                    result=pull_pending(root,mb.fetch,mb.acknowledge,limit=20)
                    failures=0
                    delay=2 if result["status"]=="LIMIT" else 30
                    heartbeat(root,"HEALTHY",count=result["acknowledged"],delay=delay)
                except Exception:
                    mb=None;failures=min(failures+1,5)
                    delay=min(300,30*2**(failures-1))
                    heartbeat(root,"RETRY_WAIT",delay=delay)
                next_pull=time.monotonic()+delay
            try:
                if collector is None:
                    collector,provider=open_collector(root)
                status=collector.step(datetime.now(timezone.utc),provider)
            except Exception:
                status="collector_unavailable"
            try:
                atomic_json(root/"collector.status.json",{
                    "status":status,"updated_at":datetime.now(timezone.utc).isoformat()})
            except OSError:
                pass  # Optional status must not terminate receipt processing.
            time.sleep(2 if status=="page_saved" else 30)
    finally:
        if collector is not None:collector.close()
        if provider is not None:provider.close()

def install_task(root, *, collect=False):
    if os.name!="nt":raise OSError("Windows required")
    local_app(root)
    load(root) # verify same-user DPAPI decryption before scheduling
    pythonw=Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():raise ValueError("pythonw not installed")
    script=Path(__file__).resolve()
    env={**os.environ,"MF_TASK_PYTHON":str(pythonw),"MF_TASK_SCRIPT":str(script),
         "MF_TASK_ROOT":str(root),"MF_TASK_CWD":str(script.parents[1]),
         "MF_TASK_COLLECT":" --collect" if collect else ""}
    # No credential in Task Scheduler args, environment or command line.
    cmd=r"""
$ErrorActionPreference='Stop'
$who=[System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action=New-ScheduledTaskAction -Execute $env:MF_TASK_PYTHON -Argument ('"'+$env:MF_TASK_SCRIPT+'" run --root "'+$env:MF_TASK_ROOT+'"'+$env:MF_TASK_COLLECT) -WorkingDirectory $env:MF_TASK_CWD
$trigger=New-ScheduledTaskTrigger -AtLogOn -User $who
$principal=New-ScheduledTaskPrincipal -UserId $who -LogonType Interactive -RunLevel Limited
$settings=New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
if (Get-ScheduledTask -TaskName 'MoneyFlowResearch-Relay' -ErrorAction SilentlyContinue) { throw 'Task already exists; stop/review existing task first' }
Register-ScheduledTask -TaskName 'MoneyFlowResearch-Relay' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'Money Flow research receipt collector (no market API)' | Out-Null
Start-ScheduledTask -TaskName 'MoneyFlowResearch-Relay'
"""
    proc=subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",cmd],
                        env=env,capture_output=True,timeout=60)
    if proc.returncode:raise OSError("task installation or start failed")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=("configure","run","install","status","configure-collector"))
    p.add_argument("--root")
    p.add_argument("--collect",action="store_true")
    p.add_argument("--quota-evidence")
    args=p.parse_args()
    try:
        root=root_path(args.root)
        if args.action=="configure":
            with exclusive(root):configure(root)
            print("RELAY_PROFILE_OK")
        elif args.action=="configure-collector":
            if not args.quota_evidence:raise ValueError("quota evidence required")
            from money_flow_surface_collect_v1 import configure
            configure(root,args.quota_evidence);print("COLLECTOR_PROFILE_OK")
        elif args.action=="install":
            install_task(root,collect=args.collect);print("RELAY_TASK_REGISTERED")
        elif args.action=="status":
            print((root/STATUS).read_text(encoding="utf-8"))
        else:
            with exclusive(root):
                local_app(root)
                cfg,pw=load(root)
                heartbeat(root,"STARTING")
                if args.collect:
                    run_with_collection(root,mailbox_factory(cfg,pw))
                else:
                    run_loop(root,mailbox_factory(cfg,pw))
    except KeyboardInterrupt:
        return
    except Exception:
        raise SystemExit("RELAY_AGENT_FAILED: check initialization, profile or task status") from None


if __name__=="__main__":
    main()
