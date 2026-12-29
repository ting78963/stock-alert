"""Read existing Render market files over an explicitly configured SSH identity.

No provider API calls, remote writes, or service restarts. Run at most once
per desired snapshot from the research workflow, never from the market loop.
"""
import argparse
import base64
import json
import sqlite3
import subprocess
from pathlib import Path

from governance_v1 import require, utcnow
from verified_inputs_v1 import canonical_sha

REMOTE = """
import base64,json,sqlite3
args=json.loads(base64.b64decode('PAYLOAD'))
c=sqlite3.connect('file:/var/data/stock-alert/shared_history_stage_v1.sqlite3?mode=ro',uri=True)
c.execute('pragma query_only=on');c.row_factory=sqlite3.Row
bars=[]
symbols=args['symbols']
for i in range(0,len(symbols),300):
    chunk=symbols[i:i+300]; marks=','.join('?' for _ in chunk)
    bars.extend(dict(r) for r in c.execute(
        'select * from daily_ohlcv where symbol in ('+marks+') and day>? order by symbol,day',
        [*chunk,args['since']]))
c.close()
with open('/var/data/stock-alert/market_data/taiex_daily.json') as f: index=json.load(f)['rows']
print(json.dumps(dict(bars=bars,index=[r for r in index if r['date']>args['since']])))
"""


def pull(surface_db, since, target, identity, known_hosts, output, run=subprocess.run):
    from datetime import date
    require(date.fromisoformat(since).isoformat() == since, "date")
    require(target and not target.startswith("-") and "@" in target, "SSH target")
    if Path(output).exists():
        raise FileExistsError(output)
    db = sqlite3.connect(Path(surface_db).resolve().as_uri() + "?mode=ro", uri=True)
    db.execute("PRAGMA query_only=ON")
    try:
        symbols = [r[0] for r in db.execute(
            "SELECT DISTINCT symbol FROM events WHERE kind='signal' AND source='B' ORDER BY symbol")]
    finally:
        db.close()
    require(symbols, "no symbols")
    encoded = base64.b64encode(json.dumps(dict(symbols=symbols, since=since)).encode()).decode()
    cmd = ["ssh", "-i", str(identity), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
           "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + str(known_hosts),
           "-o", "GlobalKnownHostsFile=NUL", target, "python", "-B", "-"]
    r = run(cmd, input=REMOTE.replace("PAYLOAD", encoded).encode(), capture_output=True, timeout=60)
    require(r.returncode == 0, "SSH read failed")
    data = json.loads(r.stdout)
    require(isinstance(data.get("bars"), list) and isinstance(data.get("index"), list), "snapshot schema")
    doc = dict(schema="dot.render-market-snapshot.v1", observed_at=utcnow(),
               sources=dict(bars="render:shared_history_stage_v1.sqlite3/daily_ohlcv",
                            index="render:market_data/taiex_daily.json"),
               sha256=canonical_sha(data), data=data)
    with Path(output).open("x", encoding="utf8") as f:
        json.dump(doc, f, ensure_ascii=True)
    return dict(bars=len(data["bars"]), index=len(data["index"]))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("surface-db", "since", "target", "identity", "known-hosts", "output"):
        p.add_argument("--" + key, required=True)
    a = p.parse_args()
    print(json.dumps(pull(a.surface_db, a.since, a.target, a.identity, a.known_hosts, a.output)))
