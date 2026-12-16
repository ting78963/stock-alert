"""Bounded read-only Fugle probe. Operator verification is required before I/O."""
import argparse
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo
from money_flow_v1 import side_of
from money_flow_budget_v1 import Budget, load_evidence
from contextlib import contextmanager

TPE=ZoneInfo("Asia/Taipei")
BASE="https://api.fugle.tw/marketdata/v1.0/stock/intraday/trades/"


def initial(symbol,day,unit):
    return {"symbol":symbol,"day":day,"unit":unit,"offset":0,"last_time":None,
            "last_volume":None,"seen":{},"requests":0,"exhausted":False,
            "sides":{s:{"count":0,"shares":0,"amount":"0"} for s in ("buy","sell","unknown")}}


def consume(state,rows):
    """Commit a whole page only after validation. A short page is not EOF."""
    s=json.loads(json.dumps(state))
    if not rows:
        s["exhausted"]=True
        return s
    for r in rows:
        if str(r.get("serial"))=="99999999":
            continue
        serial=str(r["serial"])
        ts=datetime.fromtimestamp(int(r["time"])/1_000_000,timezone.utc).astimezone(TPE)
        if ts.date().isoformat()!=s["day"] or (s["last_time"] is not None and int(r["time"])<s["last_time"]):
            raise ValueError("timestamp_order_or_date")
        price=Decimal(str(r["price"]))
        size=Decimal(str(r["size"]))
        if not price.is_finite() or price<=0 or not size.is_finite() or size<=0 or size!=size.to_integral_value():
            raise ValueError("invalid_trade")
        side=side_of(price,r.get("bid"),r.get("ask"))
        fingerprint=hashlib.sha256(json.dumps([r.get(k) for k in
            ("time","price","size","bid","ask")],sort_keys=True).encode()).hexdigest()
        if serial in s["seen"]:
            raise ValueError("duplicate_or_corrected_serial")
        s["seen"][serial]=fingerprint
        s["last_time"]=int(r["time"])
        if r.get("volume") is not None:
            s["last_volume"]=str(r["volume"])
        shares=int(size)*s["unit"]
        v=s["sides"][side]
        v["count"]+=1
        v["shares"]+=shares
        v["amount"]=str(Decimal(v["amount"])+price*shares)
    s["offset"]+=len(rows)
    return s


def summary(s):
    count=sum(v["count"] for v in s["sides"].values())
    shares=sum(v["shares"] for v in s["sides"].values())
    amount=sum((Decimal(v["amount"]) for v in s["sides"].values()),Decimal(0))
    expected=Decimal(s["last_volume"])*s["unit"] if s["last_volume"] is not None else None
    return {"date":s["day"],"requests":s["requests"],"offset":s["offset"],
            "pagination_exhausted":s["exhausted"],"trade_count":count,"shares":shares,
            "amount":str(amount),"sides":s["sides"],"last_volume_raw":s["last_volume"],
            "volume_difference_shares":str(shares-expected) if expected is not None else None,
            "note":"Reconciliation requires verified units and matching session scope."}


@contextmanager
def checkpoint_lock(path):
    # SQLite releases the OS lock on process death. Keep the lease file;
    # unlinking an active lock can allow two writers to own different inodes.
    import sqlite3
    lease=sqlite3.connect(str(path)+".lease.sqlite",timeout=0,isolation_level=None)
    try:
        try:
            lease.execute("BEGIN EXCLUSIVE")
        except sqlite3.Error:
            raise ValueError("checkpoint already in use") from None
        yield
    finally:
        lease.close()


def run(args):
    if not args.execute:
        return {"status":"not_executed","requests":0}
    if not args.budget_db or not args.checkpoint or not args.expected_date or args.max_requests<1:
        raise ValueError("persistent budget, checkpoint and date required")
    paths=[Path(x).resolve() for x in (args.budget_db,args.checkpoint,args.quota_evidence) if x]
    lease_paths=[Path(str(Path(args.checkpoint).resolve())+".lease.sqlite"),
                 Path(str(Path(args.budget_db).resolve())+".lease.sqlite")]
    if (len(paths)!=3 or len(set(paths+lease_paths))!=5
        or not Path(args.checkpoint).is_absolute()):
        raise ValueError("distinct absolute research paths required")
    evidence=load_evidence(args.quota_evidence,time.time())
    key=os.environ.get("FUGLE_API_KEY","").strip()
    if not key:
        raise ValueError("missing key")
    budget=Budget(args.budget_db,evidence)
    try:
        with checkpoint_lock(Path(args.checkpoint)):
            return _run(args,evidence,key,budget)
    finally:
        budget.close()


def _run(args,evidence,key,budget):
    # Checkpoint is private research data. Never store credentials.
    path=Path(args.checkpoint) if args.checkpoint else None
    s=initial(args.symbol,args.expected_date,evidence["shares_per_unit"])
    if path and path.exists():
        s=json.loads(path.read_text(encoding="utf-8"))
        if (s["symbol"],s["day"],s["unit"])!=(args.symbol,args.expected_date,evidence["shares_per_unit"]):
            raise ValueError("checkpoint identity mismatch")
    if s["requests"]>args.max_requests:
        raise ValueError("checkpoint exceeds total request budget")
    start=time.monotonic()
    status="request_limit"
    while not s["exhausted"] and s["requests"]<args.max_requests:
        if time.monotonic()-start>=args.max_seconds:
            status="time_limit"
            break
        # Reserve durably immediately before every HTTP attempt.
        if load_evidence(args.quota_evidence,time.time())!=evidence:
            raise ValueError("evidence changed")
        decision,wait=budget.reserve(time.time())
        if decision=="cooldown" and time.monotonic()-start+wait<args.max_seconds:
            time.sleep(wait)
            if load_evidence(args.quota_evidence,time.time())!=evidence:
                raise ValueError("evidence changed")
            decision,wait=budget.reserve(time.time())
        if decision!="reserved":
            status="budget_"+decision
            break
        url=BASE+args.symbol+"?"+urllib.parse.urlencode({"offset":s["offset"],"limit":500,"sort":"asc"})
        req=urllib.request.Request(url,headers={"X-API-KEY":key,"Accept":"application/json"})
        s["requests"]+=1
        # Persist consumed budget even on failure.
        def persist():
            if path:
                tmp=path.with_name(path.name+".tmp")
                tmp.write_text(json.dumps(s,separators=(",",":")),encoding="utf-8")
                tmp.replace(path)
        persist()
        try:
            with urllib.request.urlopen(req,timeout=min(15,args.max_seconds)) as r:
                body=json.load(r)
        except urllib.error.HTTPError as e:
            if e.code==429:
                budget.backoff(time.time())
            status="http_"+str(e.code)
            break
        except (OSError,ValueError):
            status="transport_or_format_error"
            break
        if body.get("symbol")!=args.symbol or body.get("date")!=args.expected_date or not isinstance(body.get("data"),list):
            status="identity_or_schema_error"
            break
        try:
            s=consume(s,body["data"])
        except (ValueError,KeyError,TypeError,ArithmeticError):
            status="page_validation_failed"
            break
        persist()
    if s["exhausted"]:
        status="pagination_exhausted"
    return dict(summary(s),status=status,elapsed_seconds=round(time.monotonic()-start,3))


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--symbol",choices=("2330","6166"),default="2330")
    p.add_argument("--execute",action="store_true")
    p.add_argument("--quota-evidence",help="private non-secret verified evidence JSON path")
    p.add_argument("--budget-db",help="absolute shared durable research SQLite budget path")
    p.add_argument("--expected-date")
    p.add_argument("--checkpoint",help="private research checkpoint path")
    p.add_argument("--max-requests",type=int,default=1)
    p.add_argument("--max-seconds",type=int,default=120)
    args=p.parse_args()
    if not 1<=args.max_seconds<=300:
        p.error("max-seconds must be 1..300")
    try:
        print(json.dumps(run(args),ensure_ascii=False))
    except (ValueError,KeyError,TypeError,ArithmeticError,OSError):
        print(json.dumps({"status":"safety_gate_or_invalid_data"}))
        raise SystemExit(2)

if __name__=="__main__":
    main()
