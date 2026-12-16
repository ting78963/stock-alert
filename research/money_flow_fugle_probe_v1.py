"""Bounded read-only Fugle probe. No requests without explicit quota evidence."""
import argparse
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo
from money_flow_v1 import side_of

TPE = ZoneInfo("Asia/Taipei")
BASE = "https://api.fugle.tw/marketdata/v1.0/stock/intraday/trades/"


def run(args):
    if not args.execute:
        return {"status":"not_executed", "requests":0}
    # These are operator-verified account-specific figures, not public plan defaults.
    if (not args.quota_evidence or args.account_rpm is None or args.production_peak_rpm is None
        or args.reserve_rpm is None or args.shares_per_unit is None
        or args.account_rpm <= 0 or args.production_peak_rpm < 0 or args.reserve_rpm <= 0
        or args.shares_per_unit <= 0):
        raise ValueError("verified quota, production peak, reserve and unit required")
    headroom = args.account_rpm - args.production_peak_rpm - args.reserve_rpm
    if headroom < 1 or args.max_requests > headroom or args.max_requests < 1:
        raise ValueError("request budget exceeds verified spare minute capacity")
    key = os.environ.get("FUGLE_API_KEY","").strip()
    if not key:
        raise ValueError("FUGLE_API_KEY missing")
    start = time.monotonic()
    seen = set()
    counts = {"buy":0,"sell":0,"unknown":0}
    requests = 0
    last_volume = None
    complete = False
    status = "page_limit"
    date = None
    first = last = None
    for page in range(args.max_requests):
        if time.monotonic()-start > args.max_seconds:
            status = "time_limit"
            break
        # Pace conservatively within the verified spare rate.
        if page:
            time.sleep(max(60/headroom, 0.1))
        url = BASE + args.symbol + "?" + urllib.parse.urlencode(
            {"offset":page*500,"limit":500,"sort":"asc"})
        req = urllib.request.Request(url,headers={"X-API-KEY":key,"Accept":"application/json"})
        requests += 1
        try:
            with urllib.request.urlopen(req,timeout=15) as response:
                body = json.load(response)
        except urllib.error.HTTPError as e:
            status = "http_" + str(e.code)
            break
        except (OSError, ValueError):
            status = "transport_or_format_error"
            break
        if body.get("symbol") != args.symbol or not isinstance(body.get("data"),list):
            status = "identity_or_schema_error"
            break
        if date is not None and date != body.get("date"):
            status = "date_changed"
            break
        date = body.get("date")
        rows = body["data"]
        if not rows:
            complete = True
            status = "pagination_exhausted"
            break
        for r in rows:
            if str(r.get("serial")) == "99999999":
                continue
            serial = str(r["serial"])
            if serial in seen:
                status = "duplicate_serial"
                return {"status":status,"requests":requests,"complete":False}
            seen.add(serial)
            stamp = datetime.fromtimestamp(int(r["time"])/1_000_000,timezone.utc).astimezone(TPE)
            if stamp.date().isoformat() != date or (last and stamp < last):
                return {"status":"timestamp_order_or_date_error","requests":requests,"complete":False}
            first = first or stamp
            last = stamp
            if r.get("volume") is not None:
                last_volume = r["volume"]
            size = int(r["size"])
            if size <= 0 or Decimal(str(r["price"])) <= 0:
                return {"status":"invalid_trade","requests":requests,"complete":False}
            counts[side_of(r["price"],r.get("bid"),r.get("ask"))] += 1
    return {"status":status,"date":date,"requests":requests,"unique_trades":len(seen),
            "side_estimates":counts,"pagination_exhausted":complete,"last_volume_raw":last_volume,
            "first_trade":first.isoformat() if first else None,
            "last_trade":last.isoformat() if last else None,
            "shares_per_unit_operator_verified":args.shares_per_unit,
            "elapsed_seconds":round(time.monotonic()-start,3),
            "observed_at":datetime.now(TPE).isoformat(),
            "note":"pagination exhaustion does not prove exchange completeness"}


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--symbol",choices=("2330","6166"),default="2330")
    p.add_argument("--execute",action="store_true")
    p.add_argument("--quota-evidence",help="non-secret reference to verified account and production measurements")
    p.add_argument("--account-rpm",type=int)
    p.add_argument("--production-peak-rpm",type=int)
    p.add_argument("--reserve-rpm",type=int)
    p.add_argument("--shares-per-unit",type=int)
    p.add_argument("--max-requests",type=int,default=1)
    p.add_argument("--max-seconds",type=int,default=120)
    args=p.parse_args()
    if not 1 <= args.max_seconds <= 300:
        p.error("max-seconds must be 1..300")
    try:
        print(json.dumps(run(args),ensure_ascii=False))
    except (ValueError, KeyError, TypeError, ArithmeticError):
        print(json.dumps({"status":"safety_gate_or_invalid_data","requests":"unknown"}))
        raise SystemExit(2)


if __name__ == "__main__":
    main()
