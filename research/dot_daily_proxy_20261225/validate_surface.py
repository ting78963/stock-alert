"""Exploratory D0 audit only. No strategy, ledger writes or network calls."""
import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
if (HERE/"_test_deps").is_dir(): sys.path.insert(0,str(HERE/"_test_deps"))
sys.path.insert(0,str(HERE.parent/"dot_surface_adapter_20261225"))
from surface_dot_adapter import read_signals, read_trades, UNKNOWN
from daily_proxy import Sessions, d0_print


def validate(db):
    signals=list(read_signals(db))
    days=sorted({r["trade_day"] for r in signals})
    # Ordinary-session hours are an exploratory assumption, not a certified
    # exchange calendar. This object cannot authorize ledger execution.
    cal=Sessions([dict(day=d,open_at=d+"T09:00:00+08:00",close_at=d+"T13:30:00+08:00")
                  for d in days],evidence_ref="unverified_session_hours_audit_only",complete=False)
    counts=defaultdict(Counter)
    cache={}
    for s in signals:
        if s["source"]!="B": continue
        day=s["trade_day"]; c=counts[day];c["signals"]+=1
        if s["available_at"]==UNKNOWN: c["unknown_signal"]+=1;continue
        # Hypothetical earliest decision after receipt, not an actual order.
        at=(datetime.fromisoformat(s["available_at"])+timedelta(microseconds=1)).isoformat()
        if day not in cal.rows or at>=cal.rows[day][1]:
            c["outside_session"]+=1;continue
        key=(day,s["symbol"])
        if key not in cache: cache[key]=list(read_trades(db,*key))
        result=d0_print(dict(at=at,symbol=s["symbol"],shares=1),cache[key],
            sessions=cal,as_of=cal.rows[day][1],audit_unverified=True)
        c[result["status"]]+=1
        if result["status"]=="HISTORICAL_PROXY_ONLY":
            c["unknown_origin"]+=1
        if result["status"]=="PROXY_ONLY":
            c["unknown_lock"]+=result["lock_status"]=="UNKNOWN"
            c["unknown_halt"]+=result["halt_status"]=="UNKNOWN"
    return {"scope":"B signals; one-share hypothetical, not actual strategy or fills",
            "calendar":"unverified ordinary hours; audit only","days":dict(counts)}


if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("db");p.add_argument("--out");a=p.parse_args()
    report=json.dumps(validate(a.db),ensure_ascii=False,indent=2)
    if a.out: Path(a.out).write_text(report,encoding="utf-8")
    else: print(report)

