"""Read-only aggregate source audit. Never emits raw cards or credentials."""
import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from statistics import median
from surface_dot_adapter import signal_row, UNKNOWN, stamp


def connect(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
    db.execute("PRAGMA query_only=ON")
    return db


def stages(root):
    root=Path(root)
    return sorted(set(root.glob("long-policy/days/*/stage-control.sqlite")) |
                  set(root.glob("controlled-pilot-*/stage-control.sqlite")))


def audit(path):
    result={"events":{},"trades":{},"live_quotes":{},"stages":{},"signal_coverage":{}}
    with closing(connect(path)) as db:
        for day,source,kind,n,p,r in db.execute("""SELECT trade_day,source,kind,count(*),
            sum(published_at IS NOT NULL),sum(received_at IS NOT NULL) FROM events GROUP BY 1,2,3"""):
            result["events"][f"{day}/{source}/{kind}"]=dict(n=n,published=p,received=r)
        for day,n,stocks,first,last,known_first,known_last in db.execute("""SELECT day,count(*),
            count(distinct symbol),min(traded),max(traded),min(observed),max(observed)
            FROM observations GROUP BY day"""):
            result["trades"][day]=dict(rows=n,stocks=stocks,market_first=first,market_last=last,
                observed_first=known_first,observed_last=known_last)
        for day,n,stocks,mt,ot in db.execute("""SELECT day,count(*),count(distinct symbol),
             sum(market_at IS NOT NULL),sum(observed_at IS NOT NULL) FROM flow_live_quotes GROUP BY day"""):
            result["live_quotes"][day]=dict(rows=n,stocks=stocks,market_times=mt,observed_times=ot)
        result["raw_quote_rows"]=db.execute("SELECT count(*) FROM flow_raw_quotes").fetchone()[0]
        result["f15_events"]=db.execute("SELECT count(*) FROM events WHERE source='F15'").fetchone()[0]
        result["f15_symbol_events"]=db.execute("SELECT count(*) FROM events WHERE source='F15' AND symbol IS NOT NULL").fetchone()[0]
        result["signals_with_flex"]=db.execute("SELECT count(*) FROM events WHERE kind='signal' AND flex_json IS NOT NULL").fetchone()[0]
        db.row_factory=sqlite3.Row
        last_trade={(d,s):stamp(t) for d,s,t in db.execute("""SELECT day,symbol,max(traded)
            FROM observations WHERE observed>=traded GROUP BY day,symbol""") if t}
        last_quote={(d,s):stamp(t) for d,s,t in db.execute("""SELECT day,symbol,max(market_at)
            FROM flow_live_quotes WHERE observed_at>=market_at GROUP BY day,symbol""") if t}
        observed_days=sorted({d for d,s in last_trade})
        next_day=dict(zip(observed_days,observed_days[1:]))
        lags={}
        for raw in db.execute("SELECT * FROM events WHERE kind='signal' ORDER BY trade_day,received_at"):
            r=signal_row(raw); key=raw["trade_day"]+"/"+raw["source"]
            c=result["signal_coverage"].setdefault(key,dict(signals=0,valid_clocks=0,
                later_trade=0,later_quote=0,later_both=0,next_observed_day_quote=0))
            c["signals"]+=1
            if r["available_at"]==UNKNOWN: continue
            c["valid_clocks"]+=1
            t=(raw["trade_day"],raw["symbol"]); cutoff=r["available_at"]
            trade=last_trade.get(t,"")>cutoff; quote=last_quote.get(t,"")>cutoff
            c["later_trade"]+=trade;c["later_quote"]+=quote;c["later_both"]+=trade and quote
            c["next_observed_day_quote"]+=(next_day.get(t[0]),t[1]) in last_quote
            from datetime import datetime
            lag=(datetime.fromisoformat(cutoff)-datetime.fromisoformat(r["event_time"])).total_seconds()
            lags.setdefault(key,[]).append(lag)
        for key,values in lags.items():
            result["signal_coverage"][key]["receipt_lag_seconds_median"]=median(values)
    for stage in stages(Path(path).parent):
        with closing(connect(stage)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='raw_responses'").fetchone(): continue
            endpoints=dict(db.execute("SELECT endpoint,count(*) FROM raw_responses GROUP BY endpoint"))
            shapes=Counter()
            for payload, in db.execute("SELECT payload FROM raw_responses WHERE endpoint='stock/intraday/quote'"):
                q=json.loads(payload)
                for side in ("bids","asks"):
                    v=q.get(side)
                    shape=type(v).__name__
                    if isinstance(v,list) and v:
                        shape+=":"+type(v[0]).__name__
                        if isinstance(v[0],dict): shape+=":"+",".join(sorted(v[0]))
                        elif isinstance(v[0],list): shape+=":"+",".join(type(x).__name__ for x in v[0])
                    shapes[side+"/"+shape]+=1
                for key in ("isContinuous","isLimitUpPrice","isLimitUpBid","isLimitUpAsk",
                            "isLimitDownPrice","isLimitDownBid","isLimitDownAsk","isTrial","lastUpdated"):
                    shapes[key+"/"+(type(q[key]).__name__ if key in q else "missing")]+=1
            result["stages"][str(stage.parent.name)]=dict(endpoints=endpoints,quote_shapes=dict(shapes))
    return result


if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("db");p.add_argument("--out");a=p.parse_args()
    report=json.dumps(audit(a.db),ensure_ascii=False,indent=2)
    if a.out: Path(a.out).write_text(report,encoding="utf-8")
    else: print(report)

