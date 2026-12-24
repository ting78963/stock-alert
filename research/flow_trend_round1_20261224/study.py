"""First descriptive round using the existing E′ grammar and Surface records."""
import argparse
import csv
import json
import statistics
import sys
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"trend_eprime_20261223"))
from eprime import Point, SERIES, VERSION, replay
from run_replay import ro, dt, TPE, load_points

DAYS=("2026-12-22","2026-12-23","2026-12-24")
GROUPS=SERIES[1:]
STEP=timedelta(minutes=5)


def dump(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2,default=str),encoding="utf-8")


def time_us(n):
    return datetime(1970,1,1,tzinfo=timezone.utc)+timedelta(microseconds=n)


def reconciled_points(db,xq,symbol,day):
    """Use only quotes and raw fills already received at each five minute grid.

    A quote's cumulative transaction count AND shares must match the stored
    fills through its market watermark. The source quote is a sampled value.
    """
    reconstructed,live,_,projection=load_points(db,xq,symbol,day)
    stage=xq.stage_path(db,day)
    if not stage.is_file():
        return reconstructed,live,projection,Counter()
    start=dt(day+"T09:00:00+08:00")
    stop=dt(day+"T13:25:00+08:00")
    cutoff=dt(day+"T13:31:00+08:00")
    opening=xq.opening(db,symbol,day,cutoff)
    if opening is None:
        return reconstructed,live,projection,Counter()
    op,open_us,open_known=opening
    with closing(ro(db)) as c:
        raw=list(c.execute("SELECT serial,revision,traded,observed,price,shares,side FROM observations WHERE day=? AND symbol=?",
                           (day,symbol)))
    with closing(ro(stage)) as c:
        lot=c.execute("SELECT lot FROM lots WHERE symbol=?",(symbol,)).fetchone()
        quotes=list(c.execute("SELECT observed,payload FROM raw_responses WHERE symbol=? AND endpoint='stock/intraday/quote' ORDER BY observed",
                              (symbol,)))
    if not lot or type(lot[0]) is not int or lot[0]<=0:
        return reconstructed,live,projection,Counter()
    trades=[]
    for serial,rev,traded,observed,price,shares,side in raw:
        market,known=dt(traded),dt(observed)
        amount=Decimal(price)*shares
        group=xq.classify(op,price,shares)
        trades.append((serial,rev,market,known,shares,side,amount,group))
    matched=[]
    counts=Counter()
    for observed,payload in quotes:
        q=json.loads(payload); total=q.get("total") or {}; at=dt(observed)
        if q.get("date")!=day or q.get("symbol")!=symbol or type(total.get("time")) is not int:
            continue
        market=time_us(total["time"])
        if not start<=market<stop or market>at or dt(open_known)>at:
            continue
        counts["quotes"]+=1
        visible={}
        for r in trades:
            serial,rev,mt,known,*_=r
            if mt<=market and known<=at and (serial not in visible or rev>visible[serial][1]):
                visible[serial]=r
        rows=list(visible.values())
        if (type(total.get("transaction")) is not int or type(total.get("tradeVolume")) is not int or
            len(rows)!=total["transaction"] or sum(r[4] for r in rows)!=total["tradeVolume"]*lot[0]):
            continue
        counts["matched_quotes"]+=1
        sums={g:Decimal(0) for g in xq.GROUPS}; seen=set(); unknown=set()
        for _,_,mt,_,shares,side,amount,group in rows:
            if not start<=mt<stop or round(mt.timestamp()*1_000_000)==open_us or group is None:
                continue
            seen.add(group)
            if side=="buy":sums[group]+=amount
            elif side=="sell":sums[group]-=amount
            else:unknown.add(group)
        matched.append((market,at,{g:(sums[g] if g in seen and g not in unknown else None) for g in xq.GROUPS}))
    for i,p in enumerate(live["price"]):
        end=p.market_at; begin=end-STEP
        candidates=[q for q in matched if begin<=q[0]<=end and q[1]<=end]
        if not candidates:
            continue
        market,at,values=max(candidates,key=lambda q:(q[0],q[1]))
        for g in GROUPS:
            n=values[g]
            live[g][i]=Point(end,end,n,"reconciled" if n is not None else "unknown",market,at)
        counts["matched_grid"]+=1
    return reconstructed,live,projection,counts


def future_return(points,i,horizon,base):
    j=i+horizon//5
    if j>=len(points) or base is None or points[j].value is None or base<=0:
        return None,None
    return float((points[j].value/base-1)*100),points[j].available_at


def outcomes(reconstructed,live,i):
    result={}
    for horizon in (15,30):
        value,known=future_return(reconstructed["price"],i,horizon,live["price"][i].value)
        result["r"+str(horizon)]=value
        result["known"+str(horizon)]=known
    return result


def median(xs):
    return statistics.median(xs) if xs else None


def summarize_order(states,group):
    out=[]
    for kind,scale in (("direction",None),("generation",None),("recurrence",None),("frontier","local"),("frontier","global")):
        for direction in (1,-1):
            def first(s):
                for i,state in enumerate(states[s]):
                    for e in state["events"]:
                        if e["kind"]==kind and e["direction"]==direction and e.get("scale")==scale:
                            return i
                return None
            a,b=first("price"),first(group)
            if a is None or b is None:continue
            # A gap before either first event makes the ordering uncertain.
            censored=any(states[s][i]["state"]=="unknown" for s in ("price",group) for i in range(max(a,b)+1))
            out.append(dict(kind=kind,scale=scale,direction=direction,
                            difference_minutes=(b-a)*5,censored=censored))
    return out


def first_event(state,kind,direction):
    return any(e["kind"]==kind and e["direction"]==direction for e in state["events"])


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--db",required=True);p.add_argument("--source",required=True);p.add_argument("--out",required=True)
    a=p.parse_args();sys.path.insert(0,a.source)
    import money_flow_xq_v1 as xq
    out=Path(a.out);out.mkdir(parents=True,exist_ok=True)
    with closing(ro(a.db)) as c:
        cohort=list(c.execute("SELECT day,symbol FROM observations WHERE day BETWEEN ? AND ? GROUP BY day,symbol ORDER BY day,symbol",(DAYS[0],DAYS[-1])))
        signals=list(c.execute("SELECT trade_day,symbol,signal_at,received_at,published_at,context_json FROM events WHERE kind='signal' AND source='B' AND trade_day BETWEEN ? AND ? ORDER BY trade_day,received_at",(DAYS[0],DAYS[-1])))
    signal_map={(d,s):(at,received,published,json.loads(ctx) if ctx else {}) for d,s,at,received,published,ctx in signals}
    rows=[]; orders=[]; weak=[]; restart=[]; baseline=[]; audit=[]; observations=[]
    for day,symbol in cohort:
        reconstructed,live,projection,proof=reconciled_points(a.db,xq,symbol,day)
        states={s:replay(live[s],causal=True) for s in SERIES}
        audit.append(dict(day=day,symbol=symbol,projection=projection["status"],**proof,
                          valid_points={s:sum(p.value is not None for p in live[s]) for s in SERIES}))
        for s in SERIES:
            for p in live[s]:
                observations.append(dict(day=day,symbol=symbol,series=s,market_at=p.market_at,
                    available_at=p.available_at,source_market_at=p.source_market_at,
                    source_available_at=p.source_available_at,value=p.value,quality=p.quality))
            for st in states[s]:
                for e in st["events"]:rows.append(dict(day=day,symbol=symbol,series=s,**e))
        for g in GROUPS:
            for order in summarize_order(states,g):orders.append(dict(day=day,symbol=symbol,group=g,**order))
            f=states[g]; price=states["price"]; positive=False
            for i,(ps,fs) in enumerate(zip(price,f)):
                if fs["state"]=="unknown" or ps["state"]=="unknown":
                    positive=False
                    continue
                if fs["push"]==1:positive=True
                if fs["push"]==-1 and positive:
                    if i and ps["push"]==1 and price[i-1]["push"]==1:
                        weak.append(dict(day=day,symbol=symbol,group=g,at=live[g][i].market_at,
                            **outcomes(reconstructed,live,i)))
                    positive=False
                if first_event(fs,"recurrence",1):
                    end=min(i+3,len(price)-1)
                    later=[j for j in range(i+1,end+1) if first_event(price[j],"recurrence",1)
                           and all(price[k]["state"]!="unknown" for k in range(i,j+1))]
                    same=first_event(ps,"recurrence",1)
                    complete=end==i+3 and all(price[j]["state"]!="unknown" for j in range(i,end+1))
                    restart.append(dict(day=day,symbol=symbol,group=g,at=live[g][i].market_at,
                        price_same=same,price_later=bool(later),complete=complete))
        sig=signal_map.get((day,symbol))
        if sig:
            at,received,published,ctx=sig
            available=max(dt(t) for t in (at,received,published) if t)
            for g in GROUPS:
                # Compare at the first usable trend observation after the B signal.
                # Both baselines use this same delayed decision point.
                idx=next((i for i,p in enumerate(live["price"]) if p.market_at>=available
                    and p.value is not None and states["price"][i]["state"] in ("pushing","paused")
                    and states[g][i]["state"] in ("pushing","paused")),None)
                if idx is not None:
                    st=states[g][idx]
                    baseline.append(dict(day=day,symbol=symbol,group=g,signal_class=ctx.get("signal_class") or "UNKNOWN",
                        decision_at=live[g][idx].market_at,signal_available_at=available,
                        delay_minutes=(live[g][idx].market_at-available).total_seconds()/60,
                        flow_state=(st["state"],st["push"],st["recurrent"]),
                        **outcomes(reconstructed,live,idx)))
    with (out/"events.csv").open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=["day","symbol","series","kind","direction","scale","level","market_at","available_at"])
        w.writeheader();w.writerows(rows)
    dump(out/"coverage.json",audit);dump(out/"order.json",orders)
    dump(out/"observations.json",observations)
    dump(out/"weakness.json",weak);dump(out/"recurrence.json",restart);dump(out/"signal_samples.json",baseline)
    summary={}
    for g in GROUPS:
        oo=[r for r in orders if r["group"]==g]; ww=[r for r in weak if r["group"]==g]
        rr=[r for r in restart if r["group"]==g]; bb=[r for r in baseline if r["group"]==g]
        order_summary={}
        for kind,scale in (("direction",None),("generation",None),("recurrence",None),("frontier","local"),("frontier","global")):
            subset=[r for r in oo if r["kind"]==kind and r["scale"]==scale]
            valid=[r["difference_minutes"] for r in subset if not r["censored"]]
            order_summary[kind+("_"+scale if scale else "")]=dict(pairs=len(valid),censored=len(subset)-len(valid),
                flow_first=sum(x<0 for x in valid),price_first=sum(x>0 for x in valid),same=sum(x==0 for x in valid),
                median_flow_minus_price_minutes=median(valid),
                first_observed_flow_first=sum(r["difference_minutes"]<0 for r in subset),
                first_observed_price_first=sum(r["difference_minutes"]>0 for r in subset),
                first_observed_same=sum(r["difference_minutes"]==0 for r in subset))
        forward={}
        for horizon in ("r15","r30"):
            errors=[]
            for test in bb:
                if test[horizon] is None:continue
                train=[x for x in bb if x["day"]<test["day"] and x[horizon] is not None
                       and x["known"+horizon[1:]] is not None and x["known"+horizon[1:]]<=test["decision_at"]
                       and x["signal_class"]==test["signal_class"]]
                matched=[x for x in train if x["flow_state"]==test["flow_state"]]
                if not train or not matched:continue
                b=statistics.mean(x[horizon] for x in train);v=statistics.mean(x[horizon] for x in matched)
                errors.append((abs(test[horizon]-b),abs(test[horizon]-v)))
            forward[horizon]=dict(n=len(errors),b_only_mae=statistics.mean(x[0] for x in errors) if errors else None,
                b_flow_mae=statistics.mean(x[1] for x in errors) if errors else None)
        summary[g]=dict(order=order_summary,weakness=dict(episodes=len(ww),
            n15=sum(x["r15"] is not None for x in ww),median15=median([x["r15"] for x in ww if x["r15"] is not None]),
            n30=sum(x["r30"] is not None for x in ww),median30=median([x["r30"] for x in ww if x["r30"] is not None])),
            recurrence=dict(episodes=len(rr),same_grid=sum(x["price_same"] for x in rr),
                later15=sum(x["price_later"] for x in rr),complete=sum(x["complete"] for x in rr)),
            signal_samples=len(bb),forward=forward)
    dump(out/"summary.json",dict(version=VERSION,days=DAYS,stock_days=len(cohort),b_signals=len(signals),
        valid_points={s:sum(x["valid_points"][s] for x in audit) for s in SERIES},
        proof_counts=dict(sum((Counter({k:x.get(k,0) for k in ("quotes","matched_quotes","matched_grid")}) for x in audit),Counter())),
        groups=summary))
    print("DONE",len(cohort),len(signals))


if __name__=="__main__":
    main()

