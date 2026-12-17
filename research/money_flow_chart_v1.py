"""Causal, research-only chart projections from existing 16-bin snapshots."""
from datetime import datetime, time, timedelta, timezone, date
from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3

from money_flow_signal_archive_v1 import stamp, canonical, TPE
from money_flow_v1 import CUTS, Trend, totals, MINUTE

# Candidate thresholds, not validated trading rules. Small excludes 100k;
# large includes 1m. Both are exact existing bin boundaries.
GROUP_VERSION="candidate-amount-v1"
NORMALIZATION="all-size-gross-v1"
GROUPS={"large":tuple(range(10,16)), "small":(0,)}
assert CUTS[0]==100000 and CUTS[9]==1000000


def init_chart(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS flow_group_chart (
        symbol TEXT, minute TEXT, cutoff TEXT, payload TEXT NOT NULL,
        PRIMARY KEY(symbol,minute,cutoff));
      CREATE TABLE IF NOT EXISTS flow_raw_quotes (
        symbol TEXT, market_at TEXT, observed_at TEXT, price TEXT,
        raw_bid TEXT, raw_ask TEXT, raw_unit TEXT NOT NULL, source TEXT NOT NULL,
        PRIMARY KEY(symbol,market_at,observed_at));
      CREATE INDEX IF NOT EXISTS flow_quote_lookup ON flow_raw_quotes(symbol,market_at,observed_at);
    """)


def nonnegative(value):
    if value is None:
        return None
    n=Decimal(str(value))
    if not n.is_finite() or n<0:
        raise ValueError("invalid raw quote value")
    return str(n)


def record_quote(db, *, symbol, market_at, observed_at, price, raw_bid, raw_ask,
                 unit, source):
    """Store separately supplied original quote totals; never infer from trades.
    raw_bid/raw_ask refer to Fugle tradeVolumeAtBid/AtAsk, not aggressor sides.
    """
    m,o=stamp(market_at),stamp(observed_at)
    if not re.fullmatch(r"[0-9A-Z]{4,8}",symbol) or m>o or not unit or not source:
        raise ValueError("invalid quote identity or time")
    p=nonnegative(price)
    if p is not None and Decimal(p)<=0:
        raise ValueError("invalid price")
    values=(symbol,m,o,p,nonnegative(raw_bid),nonnegative(raw_ask),unit,source)
    old=db.execute("SELECT price,raw_bid,raw_ask,raw_unit,source FROM flow_raw_quotes WHERE symbol=? AND market_at=? AND observed_at=?",values[:3]).fetchone()
    if old and tuple(old)!=values[3:]:
        raise ValueError("conflicting quote")
    db.execute("INSERT OR IGNORE INTO flow_raw_quotes VALUES (?,?,?,?,?,?,?,?)",values)


def group_amounts(snapshot, selected):
    if snapshot["status"]!="complete":
        return {"status":"UNKNOWN","buy":None,"sell":None,"unknown":None,"net":None}
    values={side:Decimal(0) for side in ("buy","sell","unknown")}
    for (bucket,side),(amount,_,_) in snapshot["bins"].items():
        if bucket in selected:
            values[side]+=amount
    return {"status":"complete",**{k:str(v) for k,v in values.items()},
            "net":str(values["buy"]-values["sell"])}


def save_group_chart(db,store,symbol,minute,cutoff):
    """Reuse Trend independently for each group, with the same causal windows."""
    states={k:Trend() for k in GROUPS}
    current=None
    for i in range(9,-1,-1):
        m=minute-i*MINUTE
        current=store.snapshot(symbol,m,cutoff)
        overall=totals(current)
        for name,buckets in GROUPS.items():
            value=totals(current,buckets)
            if value is not None:
                # Both groups use the SAME total-market turnover of this stock/minute.
                # Mid-size and UNKNOWN-direction turnover remain in the denominator.
                value["gross"]=overall["gross"]
                value["intensity"]=value["net"]/value["gross"] if value["gross"] else None
            result=states[name].push(m,value,as_of=cutoff)
            if i==0:
                entry=group_amounts(current,buckets)
                entry["trend"]={k:(str(v) if v is not None and k in
                     {"interval_net","intensity","cumulative_net"} else v)
                     for k,v in result.items() if k not in {"cumulative_net","cumulative_complete"}}
                # Each engine has its own window and never nets the groups together.
                if name=="large":
                    groups={}
                groups[name]=entry
    # Last observed trade within this minute, excluding superseded revisions.
    a,b,c=stamp(minute),stamp(minute+MINUTE),stamp(cutoff)
    row=store.db.execute("""SELECT o.price,o.traded,o.observed FROM observations o
       WHERE o.symbol=? AND o.traded>=? AND o.traded<? AND o.observed<=?
       AND NOT EXISTS (SELECT 1 FROM observations n WHERE n.symbol=o.symbol
         AND n.day=o.day AND n.serial=o.serial AND n.revision>o.revision AND n.observed<=?)
       ORDER BY o.traded DESC,o.serial DESC LIMIT 1""",(symbol,a,b,c,c)).fetchone()
    price=None if row is None else {"value":row[0],"market_at":row[1],"observed_at":row[2],"source":"trade"}
    payload={"version":GROUP_VERSION,"normalization":NORMALIZATION,"groups":groups,"price":price,
             "status":"complete" if current["status"]=="complete" else "UNKNOWN"}
    db.execute("INSERT OR REPLACE INTO flow_group_chart VALUES (?,?,?,?)",
               (symbol,stamp(minute),stamp(cutoff),canonical(payload)))


def read_chart(path, *, symbol, day, cutoff=None):
    """First-observed minute series. Late revisions remain separately stored.
    Each point carries its own cutoff; no later observation rewrites that point.
    """
    if not isinstance(symbol,str) or not re.fullmatch(r"[0-9A-Z]{4,8}",symbol):
        raise ValueError("invalid symbol")
    d=date.fromisoformat(day)
    if d.isoformat()!=day:
        raise ValueError("invalid day")
    now=datetime.now(timezone.utc)
    end=stamp(cutoff or now)
    if end>stamp(now):
        raise ValueError("future cutoff")
    end_dt=datetime.fromisoformat(end)
    start=datetime.combine(d,time(9),TPE)
    stop=datetime.combine(d,time(13,31),TPE)
    db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory=sqlite3.Row
    try:
        rows=db.execute("""SELECT minute,cutoff,payload FROM flow_group_chart t
          WHERE symbol=? AND minute>=? AND minute<? AND cutoff<=?
          AND cutoff=(SELECT MIN(n.cutoff) FROM flow_group_chart n
            WHERE n.symbol=t.symbol AND n.minute=t.minute AND n.cutoff<=?)
          ORDER BY minute""",(symbol,stamp(start),stamp(stop),end,end))
        by_minute={r["minute"]:r for r in rows}
        output=[]
        running={name:Decimal(0) for name in GROUPS}
        complete=True
        latest_known=None
        m=start
        while m<stop and m+MINUTE<=end_dt:
            key=stamp(m)
            row=by_minute.get(key)
            point={"minute":key,"known_at":None,"status":"UNKNOWN","groups":{},
                   "price":None,"raw_fugle":None}
            if row:
                data=json.loads(row["payload"])
                known=row["cutoff"]
                latest_known=max(latest_known or known,known)
                point.update(known_at=known,status=data["status"],version=data["version"],normalization=data.get("normalization"))
                if data.get("price"):
                    point["price"]=data["price"]["value"]
                    point["price_evidence"]=data["price"]
                for name in GROUPS:
                    g=data["groups"][name]
                    if g["net"] is None:
                        complete=False
                    else:
                        running[name]+=Decimal(g["net"])
                    point["groups"][name]=g
                # A previous point obtained later cannot support an earlier cutoff.
                valid=complete and latest_known<=known
                for name in GROUPS:
                    point["groups"][name]["cumulative_net"]=str(running[name]) if valid else None
                q=db.execute("""SELECT market_at,observed_at,price,raw_bid,raw_ask,raw_unit,source
                    FROM flow_raw_quotes WHERE symbol=? AND market_at>=? AND market_at<? AND observed_at<=?
                    ORDER BY market_at DESC,observed_at DESC LIMIT 1""",
                    (symbol,key,stamp(m+MINUTE),known)).fetchone()
                if q:
                    if q["price"] is not None:
                        point["price"]=q["price"]
                        point["price_evidence"]={"market_at":q["market_at"],"observed_at":q["observed_at"],"source":q["source"]}
                    point["raw_fugle"]={"tradeVolumeAtBid":q["raw_bid"],"tradeVolumeAtAsk":q["raw_ask"],
                        "unit":q["raw_unit"],"source":q["source"],"market_at":q["market_at"],
                        "observed_at":q["observed_at"]}
            else:
                complete=False
                point["groups"]={name:{"status":"UNKNOWN","buy":None,"sell":None,
                    "unknown":None,"net":None,"cumulative_net":None,"trend":None} for name in GROUPS}
            output.append(point)
            m+=MINUTE
        return {"symbol":symbol,"day":day,"cutoff":end,"version":GROUP_VERSION,
                "series":"first_observed_closed_minutes","items":output}
    finally:
        db.close()
