"""Register a new limited, interactive per-user Windows task; no elevation."""
import argparse
import csv
import datetime as dt
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

from intake import verify_repo

TASK = "DOT-HW-Intake-v1"


def run(args, **kwargs):
    return subprocess.run(args, check=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)


def install(repo, head):
    if os.name != "nt":
        raise RuntimeError("windows_required")
    verify_repo(repo, head)
    root = Path(os.environ["LOCALAPPDATA"]) / "DotIntakeHW"
    if root.exists():
        raise RuntimeError("installation_exists")
    if subprocess.run(["schtasks", "/Query", "/TN", TASK], capture_output=True).returncode == 0:
        raise RuntimeError("task_exists")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    codex = shutil.which("codex")
    if not pythonw.is_file() or not codex:
        raise RuntimeError("runtime_unavailable")
    identity = run(["whoami", "/user", "/fo", "csv", "/nh"]).stdout.decode(errors="replace")
    sid = next(csv.reader(io.StringIO(identity)))[1]
    if not sid.startswith("S-1-5-"):
        raise RuntimeError("identity_unavailable")
    root.mkdir()
    # Restrict only this newly created, empty directory before copying anything.
    run(["icacls", str(root), "/inheritance:r", "/grant:r",
         "*"+sid+":(OI)(CI)F", "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"])
    script = root / "intake.py"
    shutil.copyfile(Path(__file__).with_name("intake.py"), script)
    args = ["-B", str(script), "--state", str(root), "--repo", str(repo),
            "--head", head, "--codex", str(Path(codex).resolve())]
    run([sys.executable, *args, "--init"])
    ns = "http://schemas.microsoft.com/windows/2004/02/mit/task"
    ET.register_namespace("", ns)
    def node(parent, tag, text=None, **attrs):
        x = ET.SubElement(parent, "{"+ns+"}"+tag, attrs)
        if text is not None:
            x.text = text
        return x
    task = ET.Element("{"+ns+"}Task", {"version": "1.2"})
    triggers = node(task, "Triggers")
    trigger = node(triggers, "TimeTrigger")
    rep = node(trigger, "Repetition")
    node(rep, "Interval", "PT1M")
    node(rep, "StopAtDurationEnd", "false")
    node(trigger, "StartBoundary", (dt.datetime.now()+dt.timedelta(minutes=1)).isoformat(timespec="seconds"))
    node(trigger, "Enabled", "true")
    principal = node(node(task, "Principals"), "Principal", id="User")
    node(principal, "UserId", sid)
    node(principal, "LogonType", "InteractiveToken")
    node(principal, "RunLevel", "LeastPrivilege")
    settings = node(task, "Settings")
    for key, val in (("MultipleInstancesPolicy", "IgnoreNew"),
                     ("DisallowStartIfOnBatteries", "false"),
                     ("StopIfGoingOnBatteries", "false"), ("StartWhenAvailable", "true"),
                     ("ExecutionTimeLimit", "PT5M"), ("Enabled", "true")):
        node(settings, key, val)
    action = node(node(task, "Actions", Context="User"), "Exec")
    node(action, "Command", str(pythonw))
    node(action, "Arguments", subprocess.list2cmdline(args))
    node(action, "WorkingDirectory", str(root))
    xml = root / "task.xml"
    xml.write_bytes(ET.tostring(task, encoding="utf-16", xml_declaration=True))
    run(["schtasks", "/Create", "/TN", TASK, "/XML", str(xml)])
    print("INSTALL_REGISTERED")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--repo", required=True, type=Path)
    p.add_argument("--head", required=True)
    a = p.parse_args()
    try:
        install(a.repo.resolve(), a.head)
    except Exception as exc:
        print("INSTALL_BLOCKED", type(exc).__name__)
        raise SystemExit(1) from None
