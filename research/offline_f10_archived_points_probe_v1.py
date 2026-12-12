"""Verify F10 RAM representation against locally archived 1-minute point series.

Inputs are caller's private snapshots, not included here. This audits the data
representation only; an endpoint-complete archive is not the production F10 DB
or proof of complete provider coverage. No network I/O or database writes.
"""
import argparse
from collections import Counter,defaultdict
import csv
from datetime import date
import hashlib
import json
from pathlib import Path
import struct
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from f10_baseline_store_v1 import parse
from fugle_a_scanner_v2_4 import _F10MemoryPoints


def validate(bars, sid, snapshot=None, previous=False):
    normalized=[]
    for b in bars:
        if str(b.get("stock_id")) != sid:
            return
        stamp=str(b.get("date") or "")
        if b.get("minute"):
            stamp=stamp[:10]+"T"+str(b["minute"])
        try:
            float(b.get("volume",b.get("Trading_Volume")))
            ds=date.fromisoformat(stamp[:10])
            if snapshot and ((not previous and stamp[:10]!=snapshot) or (previous and stamp[:10]>=snapshot)):
                return
        except (ValueError,TypeError):
            return
        normalized.append((ds.isoformat(),stamp[11:19],float(b.get("volume", b.get("Trading_Volume")))))
    if not normalized or len({d for d,_,_ in normalized})!=1:
        return
    named=normalized[0][0]
    times=[t for _,t,_ in normalized]
    if times[0]!="09:00:00" or times[-1]!="13:30:00" or times!=sorted(set(times)):
        return
    if any(v<0 for _,_,v in normalized) or sum(v for _,_,v in normalized)<=0:
        return
    return (sid,named),tuple((t,v) for _,t,v in normalized)


def run(folder):
    variants=defaultdict(set)
    for f in sorted(folder.glob("stock_snapshot_*.json")):
        data=json.loads(f.read_text())
        for row in data.get("passed",[])+data.get("filtered",[]):
            sid=str(row["code"])
            for field in ("kbar_today","kbar_yesterday"):
                case=validate(row.get(field,[]) or [],sid,data["date"],field=="kbar_yesterday")
                if case:
                    key,bars=case
                    variants[key].add(bars)
    csv_groups=defaultdict(list)
    csv_counts=0
    for f in sorted(folder.glob("*_raw_1min.csv")):
        with f.open(newline="",encoding="utf-8-sig") as stream:
            for r in csv.DictReader(stream):
                csv_groups[(r["stock_id"],r["trade_date"])].append(
                    dict(stock_id=r["stock_id"],date=r["trade_date"],minute=r["time"],volume=r["volume"]))
    for (sid,ds), rows in sorted(csv_groups.items()):
        case=validate(rows,sid,ds)
        if case:
            csv_counts+=1
            key,bars=case
            variants[key].add(bars)
    conflicts=[key for key,v in variants.items() if len(v)>1]
    valid={key:next(iter(v)) for key,v in variants.items() if len(v)==1}
    tested=0
    samples=Counter()
    out_hash=hashlib.sha256()
    for (sid,ds), sequence in sorted(valid.items()):
        rows=[{"date":ds+"T"+tm+"+08:00","volume":v} for tm,v in sequence]
        result=parse(sid,{"symbol":sid,"timeframe":"1","data":rows},ds)
        assert len(result)==1 and len(result[0][2])==len(sequence)
        pts=result[0][2]
        original=[(str(tm),float(volume)) for tm,volume in pts]
        packed=_F10MemoryPoints(pts)
        assert packed.times==tuple(t for t,_ in original)
        b1=b"".join(struct.pack("!d",v) for _,v in original)
        b2=b"".join(struct.pack("!d",v) for v in packed.volumes)
        assert b1==b2,(sid,ds)
        out_hash.update(json.dumps((sid,ds,packed.times)).encode()+b2)
        tested+=len(pts)
        samples[sid]+=1
    return dict(snapshot_files=len(list(folder.glob("stock_snapshot_*.json"))),
                usable_csv_stock_days=csv_counts,curves=len(valid),
                stocks=len(samples),dates=len({day for _,day in valid}), conflicting_stock_days=len(conflicts),
                points=tested,max_days_per_stock=max(samples.values(),default=0),
                over_10_stocks=sum(v>=10 for v in samples.values()),digest=out_hash.hexdigest())


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("archive",type=Path)
    a=parser.parse_args()
    print(json.dumps(run(a.archive),sort_keys=True))
