"""Continue an isolated historical ledger with new sessions only."""
import argparse
import json
import sqlite3
from pathlib import Path
from datetime import date, timedelta
from engine import canon, at, digest
from policy_close_v2 import CloseMarket
from run_four import simulate, write_reports
from forward import calendar_2026, surface_signals, read_json, now_stamp

def extend(previous,output,days,surface,inputs):
    previous=Path(previous).resolve();out=Path(output).resolve()
    if out.exists():raise ValueError("new output required; preserve previous ledger")
    source=sqlite3.connect(previous.as_uri()+"?mode=ro",uri=True)
    source.execute("PRAGMA query_only=ON")
    try:
        if source.execute("SELECT 1 FROM dot_config WHERE id='timeline'").fetchone():
            raise ValueError("forward ledger cannot be used for historical exploration")
        out.mkdir(parents=True)
        target=sqlite3.connect(out/"dot-four.sqlite3")
        try:source.backup(target)
        finally:target.close()
    finally:source.close()
    m=CloseMarket.resume(out/"dot-four.sqlite3")
    try:
        for row in m.db.execute("SELECT payload FROM dot_config WHERE id LIKE 'history_extension:%' ORDER BY id"):
            m.days+=json.loads(row[0])["days"]
        last=m.days[-1]
        if not days or days!=sorted(set(days)) or days[0]<=last:raise ValueError("new sessions only")
        first=(date.fromisoformat(last)+timedelta(days=1)).isoformat()
        calendar=calendar_2026(first)
        if calendar["days"][:len(days)]!=days:raise ValueError("calendar gap or unverified session")
        if any(now_stamp()<at(day,"13:30:00") for day in days):
            raise ValueError("historical extension requires completed sessions")
        m.days+=days
        root=Path(inputs)
        bars=read_json(root/"bars.json",[]);index=read_json(root/"index.json",[])
        briefs=read_json(root/"briefs.json",{});proofs=read_json(root/"proofs.json",[])
        signals=[]
        for day in days:signals+=surface_signals(surface,day,min(now_stamp(),at(day,"23:59:59")))
        lineage=dict(days=days,previous_last=last,calendar=calendar["source_ref"],
                     signals_sha256=digest(signals),status="EXPLORATORY_NOT_FORWARD")
        m.db.execute("INSERT INTO dot_config VALUES (?,?)",("history_extension:"+days[-1],canon(lineage)))
        prior_closed={a:m.learn[a]["closed"] for a in ("A1","A2")}
        res=simulate(m,signals,bars,index,briefs,proofs,start_after=last)
        for a in ("A1","A2"):
            if m.learn[a]["closed"]>prior_closed[a]:m.next_round(a,at(days[-1],"23:59:59"))
        m.checkpoint(days[-1],at(days[-1],"23:59:59"))
        write_reports(m,res,out)
        (out/"extension.json").write_text(canon(lineage),encoding="utf8")
        return len(signals)
    finally:m.close()

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--previous",required=True);p.add_argument("--output",required=True)
    p.add_argument("--days",nargs="+",required=True);p.add_argument("--surface-db",required=True)
    p.add_argument("--inputs",required=True)
    a=p.parse_args()
    print("new signals:",extend(a.previous,a.output,a.days,a.surface_db,a.inputs))
if __name__=="__main__":main()

