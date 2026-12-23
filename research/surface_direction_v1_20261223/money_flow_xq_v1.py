"""XQ opening-price thresholds applied to individual observed executions.

Source: XQ 大單追蹤與成交分佈, 單別定義 table. No order identifiers are
available in the stored feed. Results therefore describe individual fills.
"""
from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import json, sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

TPE=ZoneInfo("Asia/Taipei")
GROUPS=("small","medium","large","extra")
PRICE_CUTS=tuple(map(Decimal,("10","20","30","40","50","100","200","500","1000")))
THRESHOLDS=tuple(tuple(int(n)*10000 for n in row) for row in (
 (20,40,80),(20,40,80),(25,40,80),(25,50,100),(25,50,100),
 (35,70,120),(60,120,200),(100,200,400),(150,250,400),(200,250,400)))
FIXED_CUTS=tuple(n*10000 for n in (10,20,25,35,40,50,60,70,80,100,120,150,200,250,400))
VERSION="xq-fill-v2"
DIRECTION_VERSION="known-unknown-v1"

def classify(open_price,price,shares):
    try:
        op,p=Decimal(str(open_price)),Decimal(str(price))
        if not op.is_finite() or not p.is_finite() or op<=0 or p<=0 or type(shares) is not int or shares<=0:
            return None
        return GROUPS[bisect_right(THRESHOLDS[bisect_right(PRICE_CUTS,op)],p*shares)]
    except (InvalidOperation,ValueError,TypeError):
        return None

def ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)

def stage_path(path,day):
    base=Path(path).parent
    compact=day.replace("-","")
    legacy=base/("controlled-pilot-"+compact)/"stage-control.sqlite"
    current=base/"long-policy"/"days"/compact/"stage-control.sqlite"
    return current if current.is_file() else legacy

def opening(path,symbol,day,cutoff):
    stage=stage_path(path,day)
    if not stage.is_file():return None
    limit=cutoff.astimezone(timezone.utc).isoformat(timespec="microseconds")
    with closing(ro(stage)) as db:
        ticker=db.execute("""SELECT payload,observed FROM raw_responses
          WHERE symbol=? AND endpoint='stock/intraday/ticker' AND observed<=?
          ORDER BY observed LIMIT 1""",(symbol,limit)).fetchone()
        if not ticker:return None
        t=json.loads(ticker[0])
        if (t.get("date")!=day or t.get("isDisposition") is not False
            or t.get("isSpecificAbnormally") is not False or t.get("matchingInterval")!=0):
            return None
        for payload,at in db.execute("""SELECT payload,observed FROM raw_responses
          WHERE symbol=? AND endpoint='stock/intraday/quote' AND observed<=?
          ORDER BY observed""",(symbol,limit)):
            q=json.loads(payload)
            try:
                op=Decimal(str(q["openPrice"]));us=q["openTime"]
                if (q.get("symbol")!=symbol or q.get("date")!=day or not op.is_finite()
                    or op<=0 or type(us) is not int):continue
                mt=datetime.fromtimestamp(us/1_000_000,timezone.utc)
                if mt.astimezone(TPE).date().isoformat()!=day or mt>datetime.fromisoformat(at):continue
                return op,us,max(at,ticker[1])
            except (KeyError,TypeError,ValueError,InvalidOperation,OverflowError):continue
    return None

def projection(path,symbol,day,cutoff):
    if cutoff.utcoffset() is None:raise ValueError("timezone_required")
    cut=cutoff.astimezone(timezone.utc).isoformat(timespec="microseconds")
    op=opening(path,symbol,day,cutoff)
    if op is None:return {"version":VERSION,"status":"UNKNOWN","points":[]}
    open_price,open_us,open_known=op
    stage=stage_path(path,day)
    with closing(ro(path)) as db, closing(ro(stage)) as st:
        rows=db.execute("""SELECT traded,observed,price,shares,side FROM observations o
          WHERE symbol=? AND day=? AND observed<=? AND NOT EXISTS
          (SELECT 1 FROM observations n WHERE n.symbol=o.symbol AND n.day=o.day
           AND n.serial=o.serial AND n.revision>o.revision AND n.observed<=?)
          ORDER BY traded,serial""",(symbol,day,cut,cut)).fetchall()
        lot=st.execute("SELECT lot FROM lots WHERE symbol=?",(symbol,)).fetchone()
        job=db.execute("""SELECT offset,volume,checked_at FROM surface_backfill_jobs
          WHERE day=? AND symbol=? AND state='exhausted_as_of' AND checked_at<=?""",
          (day,symbol,cut)).fetchone()
        cursor=db.execute("""SELECT offset,last_market_us,last_attempt FROM surface_flow_cursor
          WHERE day=? AND symbol=? AND last_attempt<=? AND status IN ('page_saved','awaiting_new_trades')""",
          (day,symbol,cut)).fetchone()
        state=st.execute("SELECT v FROM state WHERE k=?",("volume:"+symbol,)).fetchone()
    shares=sum(r[3] for r in rows)
    watermark=None;proof=None
    if lot and type(lot[0]) is int and lot[0]>0:
        unit=lot[0]
        if job and shares==job[1]*unit and len(rows)<=job[0]:
            watermark=10**20;proof=job[2]
        elif cursor and state:
            v=json.loads(state[0])
            if (v.get("offset")==cursor[0]==len(rows) and shares==v.get("volume",-1)*unit
                and cursor[1] is not None):
                watermark=cursor[1];proof=cursor[2]
    if watermark is None:
        return {"version":VERSION,"status":"UNKNOWN","points":[]}
    start=datetime.fromisoformat(day+"T09:00:00+08:00")
    end=datetime.fromisoformat(day+"T13:25:00+08:00")
    prices={}
    buckets=defaultdict(lambda:defaultdict(lambda:[Decimal(0),0,0,False,Decimal(0),0]))
    for traded,observed,price,qty,side in rows:
        at=datetime.fromisoformat(traded);us=round(at.timestamp()*1_000_000)
        if us==open_us or not start<=at<end:continue
        minute=int((at-start).total_seconds()//60)
        group=classify(open_price,price,qty)
        if group is None:continue
        prices[minute]=str(price)
        a=buckets[minute][group];amount=Decimal(price)*qty
        if side=="buy":a[0]+=amount
        elif side=="sell":a[0]-=amount
        else:a[3]=True;a[4]+=amount;a[5]+=1
        a[1]+=1;a[2]+=qty
    known=max(open_known,proof,max((r[1] for r in rows),default=open_known))
    cum={g:Decimal(0) for g in GROUPS};tainted=set();seen=set();points=[]
    # Display-only ledger. Strict research slots [0:4] are unchanged.
    totals={g:{"known_net":Decimal(0),"unknown_gross":Decimal(0),"known_count":0,"unknown_count":0,"unknown_minutes":0} for g in GROUPS}
    for m in range(265):
        minute_us=round((start+timedelta(minutes=m+1)).timestamp()*1_000_000)
        if minute_us>watermark:break
        by=buckets.get(m,{})
        values={};unknown={}
        for g in GROUPS:
            a=by.get(g)
            if a:
                q=totals[g];count=a[1]-a[5]
                q["known_net"]+=a[0];q["unknown_gross"]+=a[4]
                q["known_count"]+=count;q["unknown_count"]+=a[5]
                if a[5]:
                    q["unknown_minutes"]+=1
                    # Sparse: known minutes already have their exact net in slot 0.
                    unknown[g]=[str(a[0]) if count else None,str(a[4]),a[5]]
            if a and a[3]:tainted.add(g)
            if a and not a[3]:
                cum[g]+=a[0];seen.add(g)
            # No observed group trade is represented by null. Once a direction
            # is unknown, the full cumulative amount remains unknown.
            values[g]=[str(a[0]) if a and not a[3] else None,
                       str(cum[g]) if g in seen and g not in tainted else None,
                       a[1] if a else 0,a[2] if a else 0]
        if by:
            if unknown:values["direction_unknown"]=unknown
            values["price"]=prices[m]
            points.append([m,values])
    for q in totals.values():
        q["known_net"]=str(q["known_net"]) if q["known_count"] else None
        q["unknown_gross"]=str(q["unknown_gross"]) if q["known_count"]+q["unknown_count"] else None
    return {"version":VERSION,"status":"OBSERVED_FILL","known_at":known,
            "open_price":str(open_price),"points":points,
            "direction_v1":{"version":DIRECTION_VERSION,"groups":totals}}

