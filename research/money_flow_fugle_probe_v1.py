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
            "volume_difference_shares":shares-expected if expected is not None else None,
            "note":"Volume reconciliation assumes verified common units and matching session scope."}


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


def run(args):
    if not args.execute:
        return {"status":"not_executed","requests":0}
    if (not args.quota_evidence or args.account_rpm is None or args.production_peak_rpm is None
        or args.reserve_rpm is None or args.shares_per_unit is None
        or args.account_rpm<=0 or args.production_peak_rpm<0 or args.reserve_rpm<=0
        or args.shares_per_unit<=0 or args.max_requests<1 or not args.expected_date):
        raise ValueError("verified quota, production peak, reserve, date and units required")
    headroom=args.account_rpm-args.production_peak_rpm-args.reserve_rpm
    if headroom<1:
        raise ValueError("no verified headroom")
    key=os.environ.get("FUGLE_API_KEY","").strip()
    if not key:
        raise ValueError("missing key")
    # Checkpoint is private research data. Never store credentials.
    path=Path(args.checkpoint) if args.checkpoint else None
    s=initial(args.symbol,args.expected_date,args.shares_per_unit)
    if path and path.exists():
        s=json.loads(path.read_text(encoding="utf-8"))
        if (s["symbol"],s["day"],s["unit"])!=(args.symbol,args.expected_date,args.shares_per_unit):
            raise ValueError("checkpoint identity mismatch")
    if s["requests"]>args.max_requests:
        raise ValueError("checkpoint exceeds total request budget")
    start=time.monotonic()
    status="request_limit"
    while not s["exhausted"] and s["requests"]<args.max_requests:
        if time.monotonic()-start>=args.max_seconds:
            status="time_limit"
            break
        if s["requests"]:
            delay=60/headroom
            if time.monotonic()-start+delay>=args.max_seconds:
                status="time_limit"
                break
            time.sleep(delay)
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
    p.add_argument("--quota-evidence",help="non-secret reference to operator-verified account and production peak")
    for name in ("account-rpm","production-peak-rpm","reserve-rpm","shares-per-unit"):
        p.add_argument("--"+name,type=int)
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
