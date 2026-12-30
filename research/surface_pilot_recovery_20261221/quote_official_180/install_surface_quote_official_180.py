"""Manual, hash-guarded Surface-only installer. No provider API or task changes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime

def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def content_hash(path):
    return digest(path.read_text(encoding="utf-8")) if path.is_file() else None

def load_bundle(bundle):
    obj=json.loads(bundle.read_text(encoding="utf-8"))
    if obj.get("schema")!="surface-quote-efficient-overlay-v4":raise ValueError("wrong overlay schema")
    files=obj["files"]
    if len(files)!=5:raise ValueError("unexpected file count")
    for name,f in files.items():
        if not re.fullmatch(r"(?:test_)?money_flow_[a-z0-9_]+\.py",name):raise ValueError("invalid filename")
        if digest(f["text"])!=f["new_sha256"]:raise ValueError("candidate integrity: "+name)
        compile(f["text"],name,"exec")
    return files

def verify(source,files):
    if not source.is_dir() or source.is_symlink():raise ValueError("invalid source dir")
    actual={}
    for name,f in files.items():
        p=source/name
        if p.is_symlink():raise ValueError("symlink not allowed: "+name)
        actual[name]=content_hash(p)
    for label,key in (("candidate","new_sha256"),("base","base_sha256"),("previous","previous_sha256"),("v3","v3_sha256")):
        if all(actual[name]==f[key] for name,f in files.items()):
            return label
    raise ValueError("mixed or changed source; review locally, do not overwrite")

def isolated_test(source,files):
    with tempfile.TemporaryDirectory(prefix="money-flow-recovery-tests-") as td:
        work=Path(td);code=work/"research";code.mkdir()
        for p in source.glob("*.py"):
            if p.is_file() and not p.is_symlink():shutil.copy2(p,code/p.name)
        for name,f in files.items():(code/name).write_text(f["text"],encoding="utf-8")
        env={**os.environ,"LOCALAPPDATA":str(work/"test-data"),"PYTHONDONTWRITEBYTECODE":"1"}
        subprocess.run([sys.executable,"-B","-m","unittest","test_money_flow_render_health_v1",
                        "test_money_flow_stage_readback_v1","test_money_flow_daily_recovery_v2","test_money_flow_quote_live_v3"],
                       cwd=code,env=env,check=True)

def sqlite_backup(src,dst):
    if src.is_symlink() or not src.is_file():raise ValueError("missing or symbolic database: "+src.name)
    origin=sqlite3.connect(src.resolve().as_uri()+"?mode=ro",uri=True,timeout=10)
    target=sqlite3.connect(dst)
    try:
        origin.backup(target)
        if target.execute("PRAGMA integrity_check").fetchone()[0]!="ok":raise ValueError("backup integrity failed")
    finally:target.close();origin.close()

def replace(path,text):
    fd,temp=tempfile.mkstemp(prefix=".surface-efficient-",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8",newline="\n") as f:
            f.write(text);f.flush();os.fsync(f.fileno())
        os.replace(temp,path)
    finally:
        if os.path.exists(temp):os.unlink(temp)

def install(source,root,files):
    baseline=verify(source,files)
    if baseline=="candidate":print("ALREADY_INSTALLED");return
    isolated_test(source,files)
    if verify(source,files)!=baseline:raise ValueError("source changed while testing")
    if not root.is_dir() or root.is_symlink():raise ValueError("invalid local data root")
    backup=root/"backups"/("surface-efficient-"+datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    backup.mkdir(parents=True,exist_ok=False)
    code=backup/"code";code.mkdir()
    for name,f in files.items():
        if (source/name).is_file():shutil.copy2(source/name,code/name)
    sqlite_backup(root/"research.sqlite",backup/"research.sqlite")
    old=root/"controlled-pilot-20261221"
    for name in ("stage-control.sqlite","surface-budget.sqlite"):
        sqlite_backup(old/name,backup/name)
    print("BACKUP_OK",backup)
    if verify(source,files)!=baseline:raise ValueError("source changed before install")
    changed=[]
    try:
        for name,f in files.items():
            replace(source/name,f["text"]);changed.append(name)
        if verify(source,files)!="candidate":raise ValueError("verification failed")
    except BaseException:
        for name in reversed(changed):
            if (code/name).is_file():shutil.copy2(code/name,source/name)
            elif (source/name).is_file() and content_hash(source/name)==files[name]["new_sha256"]:(source/name).unlink()
        raise
    print("INSTALLED_CANDIDATE",source)
    print("No task changed; explicitly upgrade the unstarted day policy and restart only the existing Chart publisher.")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=["check","test","apply"])
    p.add_argument("--source",type=Path,required=True)
    p.add_argument("--bundle",type=Path,default=Path(__file__).resolve().parent/"surface-quote-official-180-overlay.json")
    p.add_argument("--data-root",type=Path)
    p.add_argument("--confirm-stopped",action="store_true",help="operator verified collector and old chart publisher stopped")
    a=p.parse_args();files=load_bundle(a.bundle)
    source=a.source.resolve();status=verify(source,files)
    print("HASH_CHECK_OK",status,len(files))
    if a.action=="test":isolated_test(source,files)
    elif a.action=="apply":
        if not a.confirm_stopped or not a.data_root:raise ValueError("verify stopped processes and supply data root")
        install(source,a.data_root.resolve(),files)

if __name__=="__main__":main()
