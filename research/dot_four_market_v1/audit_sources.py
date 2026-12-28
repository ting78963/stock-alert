"""Read-only evidence inventory. Prints counts and timestamps, never payloads."""
import argparse
import json
import sqlite3
from pathlib import Path
from collections import Counter

def json_file(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))

def audit(dbpath,f15root,bars,index):
    db=sqlite3.connect(Path(dbpath).resolve().as_uri()+"?mode=ro",uri=True)
    db.execute("PRAGMA query_only=ON")
    out={}
    try:
        for table in ("events","observations","flow_raw_quotes","flow_live_quotes",
                      "minute_proofs","surface_minute_provisional"):
            out[table]={"rows":db.execute("SELECT COUNT(*) FROM "+table).fetchone()[0]}
        for table in ("flow_raw_quotes","flow_live_quotes"):
            out[table]["both_clocks"]=db.execute("SELECT COUNT(*) FROM "+table+
                " WHERE market_at IS NOT NULL AND observed_at IS NOT NULL").fetchone()[0]
        out["observations"]["both_clocks"]=db.execute("""SELECT COUNT(*) FROM observations
            WHERE traded IS NOT NULL AND observed IS NOT NULL""").fetchone()[0]
        out["signals"]={"B":db.execute("SELECT COUNT(*) FROM events WHERE kind='signal' AND source='B'").fetchone()[0]}
    finally:db.close()
    f15=Counter()
    for p in Path(f15root).rglob("*.json"):
        try:
            j=json_file(p);snap=j.get("production_event_snapshot") or {}
            f15["files"]+=1
            f15["built_at"]+=bool(j.get("built_at_taipei"))
            f15["live_known_time"]+=bool(snap.get("live_known_time"))
            f15["received_at"]+=bool(snap.get("received_at"))
        except (ValueError,AttributeError):f15["invalid"]+=1
    out["f15"]=dict(f15)
    for label,paths in (("daily",bars),("index",index)):
        counts=Counter()
        for path in paths:
            j=json_file(path);rows=j.get("rows",[]) if isinstance(j,dict) else j
            for r in rows:
                counts["rows"]+=1
                counts["available_at"]+=bool(r.get("available_at"))
                counts["source_ref"]+=bool(r.get("source_ref"))
        out[label]=dict(counts)
    out["interpretation"]={
        "f15":"build time and live_known_time are not LINE receipt or historical execution proof",
        "daily":"last_success_utc per symbol is not per-bar availability",
        "quotes":"bid/ask counts do not prove executable price, lot type or lock state",
        "brief":"delivery marker records sent_date only; raw original and receipt time UNKNOWN"}
    return out

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--surface-db",required=True);p.add_argument("--f15-root",required=True)
    p.add_argument("--bars",action="append",default=[]);p.add_argument("--index",action="append",default=[])
    a=p.parse_args()
    print(json.dumps(audit(a.surface_db,a.f15_root,a.bars,a.index),ensure_ascii=False,indent=2))
if __name__=="__main__":main()

