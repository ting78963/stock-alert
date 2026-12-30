"""Opt-in SSH read of the observer archive, with local receipt timestamps.

Requires the observer to be installed by its owner. No LINE calls or task
installation. SSH host-key verification is mandatory.
"""
import argparse
import base64
import json
import sqlite3
import subprocess
import tempfile
from datetime import date
from pathlib import Path, PurePosixPath

from brief_ingest_v1 import ingest, publish_briefs
from engine import digest
from evidence_archive_v1 import Archive
from governance_v1 import require, utcnow

REMOTE = """
import base64,json,sqlite3,pathlib
args=json.loads(base64.b64decode('PAYLOAD'))
db=sqlite3.connect(pathlib.Path(args['path']).as_uri()+'?mode=ro',uri=True)
db.execute('pragma query_only=on')
rows=[]
for ident,kind,at,sha,raw in db.execute("select id,kind,available_at,digest,payload from evidence where kind in ('brief','brief_transport') order by rowid"):
    if json.loads(raw).get('day') == args['day']:
        rows.append([ident,kind,at,sha,raw])
db.close()
print(json.dumps(rows))
"""


def pull_ingest(target, identity, known_hosts, remote_path, day, archive,
                clock=utcnow, run=subprocess.run):
    require(target and not target.startswith("-") and "@" in target, "SSH target")
    path = PurePosixPath(remote_path)
    require(path.is_absolute() and str(path).startswith("/var/data/stock-alert/")
            and ".." not in path.parts, "remote archive path")
    require(date.fromisoformat(day).isoformat() == day, "day")
    payload = base64.b64encode(json.dumps(dict(path=str(path), day=day)).encode()).decode()
    cmd = ["ssh", "-i", str(identity), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
           "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + str(known_hosts),
           "-o", "GlobalKnownHostsFile=NUL", target, "python", "-B", "-"]
    response = run(cmd, input=REMOTE.replace("PAYLOAD", payload).encode(),
                   capture_output=True, timeout=30)
    require(response.returncode == 0, "SSH read failed")
    rows = json.loads(response.stdout)
    require(isinstance(rows, list), "archive response")
    with tempfile.TemporaryDirectory() as d:
        staged = Path(d) / "source.sqlite3"
        db = sqlite3.connect(staged)
        try:
            db.execute("CREATE TABLE evidence(id TEXT,kind TEXT,available_at TEXT,digest TEXT,payload TEXT)")
            for ident, kind, at, sha, raw in rows:
                value = json.loads(raw)
                require(kind in ("brief", "brief_transport") and value.get("day") == day
                        and digest(value) == sha, "archive row integrity")
                db.execute("INSERT INTO evidence VALUES (?,?,?,?,?)", (ident, kind, at, sha, raw))
            db.commit()
        finally:
            db.close()
        return ingest(staged, archive, clock)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("target", "identity", "known-hosts", "remote-path", "day", "archive", "output"):
        p.add_argument("--" + key, required=True)
    a = p.parse_args()
    archive = Archive(a.archive)
    try:
        added = pull_ingest(a.target, a.identity, a.known_hosts, a.remote_path, a.day, archive)
        print(json.dumps(dict(added=added, days=publish_briefs(archive, a.output))))
    finally:
        archive.close()
