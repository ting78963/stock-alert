"""Inventory existing storage without changing production databases."""
import argparse
import hashlib
import json
from contextlib import closing
from pathlib import Path
from run_replay import ro, dump


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--db",required=True)
    p.add_argument("--stage",required=True)
    p.add_argument("--out",required=True)
    a=p.parse_args()
    result={}
    with closing(ro(a.db)) as c:
        result["tables"]={}
        for (name,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            cols=[r[1] for r in c.execute('PRAGMA table_info("'+name+'")')]
            result["tables"][name]=dict(columns=cols,rows=c.execute('SELECT count(*) FROM "'+name+'"').fetchone()[0])
        result["events_by_day"]=list(c.execute("SELECT trade_day,kind,source,count(*),sum(published_at IS NOT NULL),sum(context_json IS NOT NULL) FROM events GROUP BY 1,2,3 ORDER BY 1,2,3"))
        result["trades_by_day"]=list(c.execute("SELECT day,count(*),count(DISTINCT symbol),min(traded),max(traded),min(observed),max(observed) FROM observations GROUP BY day ORDER BY day"))
        result["directions"]=list(c.execute("SELECT day,side,count(*) FROM observations GROUP BY day,side ORDER BY day,side"))
        result["quotes"]=list(c.execute("SELECT day,count(*),count(DISTINCT symbol),min(observed_at),max(observed_at) FROM flow_live_quotes GROUP BY day"))
        result["minute_proofs"]=c.execute("SELECT count(*) FROM minute_proofs").fetchone()[0]
        result["requested_3036"]=dict(trades=c.execute("SELECT count(*) FROM observations WHERE symbol='3036' AND day='2026-12-23'").fetchone()[0],
            events=c.execute("SELECT count(*) FROM events WHERE symbol='3036' AND trade_day='2026-12-23'").fetchone()[0])
        result["6112_events"]=[]
        for eid,src,signal,received,published,flex,context in c.execute(
          "SELECT event_id,source,signal_at,received_at,published_at,flex_json,context_json FROM events WHERE symbol='6112' AND trade_day='2026-12-23'"):
            ctx=json.loads(context) if context else {}
            result["6112_events"].append(dict(event_id=eid,source=src,signal_at=signal,received_at=received,
                published_at=published,flex_present=bool(flex),context_fields=sorted(ctx),
                recognition_price=ctx.get("recognition_price"),live_known_time=ctx.get("live_known_time")))
        result["provisional_payload_fields"]={}
        for (payload,) in c.execute("SELECT payload FROM surface_minute_provisional WHERE symbol='6112' LIMIT 1"):
            obj=json.loads(payload)
            result["provisional_payload_fields"]=dict(fields=sorted(obj),bin_indices=sorted({b[0] for b in obj.get("bins",[])}))
    with closing(ro(a.stage)) as c:
        result["stage_endpoints"]=list(c.execute("SELECT endpoint,count(*),min(observed),max(observed) FROM raw_responses GROUP BY endpoint ORDER BY endpoint"))
        opens={}
        for symbol,observed,payload in c.execute("SELECT symbol,observed,payload FROM raw_responses WHERE endpoint='stock/intraday/quote' ORDER BY observed"):
            q=json.loads(payload)
            item=opens.setdefault(symbol,dict(values=set(),first=observed,fields=set()))
            if q.get("openPrice") is not None:item["values"].add(str(q["openPrice"]))
            item["fields"].update(k for k in ("openTime","avgPrice","highPrice","highTime","lowPrice","lowTime","closeTime") if q.get(k) is not None)
        result["opening_snapshots"]={s:dict(values=sorted(v["values"]),first_observed=v["first"],fields=sorted(v["fields"])) for s,v in opens.items()}
    here=Path(__file__).resolve().parent
    result["research_code_sha256"]={n:hashlib.sha256((here/n).read_bytes()).hexdigest() for n in
        ("eprime.py","run_replay.py","test_eprime.py","audit_assets.py")}
    dump(Path(a.out),result)


if __name__=="__main__":
    main()
