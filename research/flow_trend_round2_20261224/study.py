"""Issue 119. Read-only historical event-time replay and separate availability audit."""
import argparse
import json
import sys
from collections import Counter, defaultdict
from contextlib import closing
from datetime import timedelta, timezone
from decimal import Decimal
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'trend_eprime_20261223'))
from eprime import Point, SERIES, replay, relations
from run_replay import dt, ro

GROUPS = SERIES[1:]
DAYS = ('2026-12-22', '2026-12-23', '2026-12-24')
STEP = timedelta(minutes=5)
KINDS = (('direction', None), ('generation', None), ('pause', None), ('recurrence', None),
         ('frontier', 'local'), ('frontier', 'global'))


def historical(db, xq, symbol, day):
    start = dt(day + 'T09:00:00+08:00')
    cutoff = dt(day + 'T13:30:00+08:00') + timedelta(days=1)
    pr = xq.projection(db, symbol, day, cutoff)
    known = dt(pr.get('known_at'))
    # Reuse XQ's proof conditions to determine the verified watermark, including
    # empty intervals. An exhausted page alone is insufficient.
    watermark = None
    if pr['status'] == 'OBSERVED_FILL' and known:
        cut = cutoff.astimezone(timezone.utc).isoformat(timespec='microseconds')
        with closing(ro(db)) as c, closing(ro(xq.stage_path(db, day))) as st:
            rows = c.execute('''SELECT serial,shares FROM observations o WHERE symbol=? AND day=? AND observed<=?
              AND NOT EXISTS (SELECT 1 FROM observations n WHERE n.symbol=o.symbol AND n.day=o.day
              AND n.serial=o.serial AND n.revision>o.revision AND n.observed<=?)''', (symbol,day,cut,cut)).fetchall()
            lot = st.execute('SELECT lot FROM lots WHERE symbol=?',(symbol,)).fetchone()
            job = c.execute("SELECT offset,volume,checked_at FROM surface_backfill_jobs WHERE day=? AND symbol=? AND state='exhausted_as_of' AND checked_at<=?",(day,symbol,cut)).fetchone()
            cursor = c.execute("SELECT offset,last_market_us,last_attempt FROM surface_flow_cursor WHERE day=? AND symbol=? AND last_attempt<=? AND status IN ('page_saved','awaiting_new_trades')",(day,symbol,cut)).fetchone()
            state = st.execute('SELECT v FROM state WHERE k=?',('volume:'+symbol,)).fetchone()
        if lot and type(lot[0]) is int and lot[0] > 0:
            shares = sum(r[1] for r in rows)
            if job and shares == job[1]*lot[0] and len(rows) <= job[0]:
                watermark = 10**20
            elif cursor and state:
                v = json.loads(state[0])
                if v.get('offset') == cursor[0] == len(rows) and shares == v.get('volume',-1)*lot[0]:
                    watermark = cursor[1]
    minutes = dict(pr.get('points', [])) if watermark is not None else {}
    result = {s: [] for s in SERIES}
    price = None
    tainted = set()
    sums = {s: Decimal(0) for s in GROUPS}
    for i in range(53):  # XQ projection excludes the 13:25 closing auction onward
        end = start + STEP*(i+1)
        for m in range(i*5, (i+1)*5):
            v = minutes.get(m)
            if not v: continue
            if v.get('price') is not None: price = Decimal(v['price'])
            unknown = v.get('direction_unknown', {})
            for s in GROUPS:
                if s in unknown: tainted.add(s)
                if v[s][0] is not None: sums[s] += Decimal(v[s][0])
        covered = watermark is not None and round(end.timestamp()*1_000_000) <= watermark
        for s in SERIES:
            value = price if s == 'price' else None if s in tainted else sums[s]
            if not covered: value = None
            result[s].append(Point(end, max(end,known) if known else end, value,
                                   'reconstructed' if value is not None else 'unknown'))
    return result, known


def event_list(states, kind, scale, direction):
    return [(i,e) for i,st in enumerate(states) for e in st['events']
            if e['kind']==kind and e.get('scale')==scale and e['direction']==direction]


def main():
    p=argparse.ArgumentParser()
    for arg in ('db','source','live','out'): p.add_argument('--'+arg,required=True)
    a=p.parse_args(); sys.path.insert(0,a.source)
    import money_flow_xq_v1 as xq
    out=Path(a.out); out.mkdir(parents=True,exist_ok=True)
    # Round 1 saved observations are used only for the separate availability audit.
    live={}
    for row in json.loads(Path(a.live).read_text(encoding='utf-8-sig')):
        key=(row['day'],row['symbol'],row['series'])
        live.setdefault(key,[]).append(Point(dt(row['market_at']),dt(row['available_at']),
            Decimal(row['value']) if row['value'] is not None else None,row['quality'],
            dt(row.get('source_market_at')),dt(row.get('source_available_at'))))
    with closing(ro(a.db)) as c:
        cohort=c.execute('SELECT day,symbol FROM observations WHERE day BETWEEN ? AND ? GROUP BY day,symbol ORDER BY day,symbol',(DAYS[0],DAYS[-1])).fetchall()
        signals=c.execute("SELECT trade_day,symbol,signal_at,received_at,published_at FROM events WHERE kind='signal' AND source='B' AND trade_day BETWEEN ? AND ? ORDER BY received_at",(DAYS[0],DAYS[-1])).fetchall()
    sig={(d,s):(dt(t),dt(r),dt(pub)) for d,s,t,r,pub in signals}
    details=[]; orders=[]; outcomes=[]; coverage=defaultdict(Counter); post_states=defaultdict(Counter)
    restart_checks=defaultdict(Counter)
    for day,symbol in cohort:
        if (day,symbol) not in sig: continue
        signal,received,published=sig[day,symbol]
        pts,known=historical(a.db,xq,symbol,day)
        states={s:replay(pts[s],causal=False) for s in SERIES}
        idx=max((i for i,p in enumerate(pts['price']) if p.market_at<=signal),default=-1)
        for g in GROUPS:
            pre=range(idx+1); post=range(idx+1,53)
            last_push=0
            for i in range(53):
                st=states[g][i]
                if i>idx:
                    post_states[g][st['state']+':'+str(st['push'])]+=1
                    if st['state']!='unknown' and st['push']==-1 and last_push==1:
                        post_states[g]['up_to_down']+=1
                        base=pts['price'][i].value; returns={}
                        for h in (15,30):
                            j=i+h//5; end=pts['price'][j].value if j<53 else None
                            returns[str(h)]=float((end/base-1)*100) if base and end is not None else None
                        outcomes.append(dict(day=day,symbol=symbol,group=g,kind='weakening',scale=None,
                            direction=-1,at=pts[g][i].market_at,returns=returns))
                    if any(e['kind']=='recurrence' and e['direction']==1 for e in st['events']):
                        rc=restart_checks[g]; rc['events']+=1
                        end=min(i+3,52)
                        if any(e['kind']=='recurrence' and e['direction']==1 for e in states['price'][i]['events']):
                            rc['same_grid']+=1
                        if any(any(e['kind']=='recurrence' and e['direction']==1 for e in states['price'][j]['events'])
                               and all(states['price'][k]['state']!='unknown' for k in range(i,j+1))
                               for j in range(i+1,end+1)):
                            rc['later15']+=1
                        if end==i+3 and all(states['price'][k]['state']!='unknown' for k in range(i,end+1)):
                            rc['complete15']+=1
                if st['state']=='unknown': last_push=0
                elif st['push']: last_push=st['push']
            for period,indices in (('pre',pre),('post',post)):
                counter=coverage[(g,period)]
                for i in indices:
                    counter['grid']+=1
                    for s in ('price',g):
                        if pts[s][i].value is not None: counter['price' if s=='price' else 'flow']+=1
                    if pts['price'][i].value is not None and pts[g][i].value is not None: counter['paired']+=1
                    for s in ('price',g):
                        lp=live.get((day,symbol,s),[])
                        if i<len(lp) and lp[i].value is not None: counter['live_price' if s=='price' else 'live_flow']+=1
            if idx>=0:
                fs,ps=states[g][idx],states['price'][idx]
                relation=relations({'price':ps,g:fs,**{s:states[s][idx] for s in SERIES if s not in ('price',g)}})['price:'+g]
                known_at_signal=bool(known and known<=received and pts[g][idx].value is not None)
                lp=live.get((day,symbol,g),[]); pp=live.get((day,symbol,'price'),[])
                live_state=replay(lp,causal=True)[idx] if idx<len(lp) else None
                live_price=replay(pp,causal=True)[idx] if idx<len(pp) else None
                details.append(dict(day=day,symbol=symbol,group=g,signal=signal,received=received,
                    last_grid=pts[g][idx].market_at,history_available_at=known,
                    history_available_by_receipt=known_at_signal,
                    historical_direction=fs['direction_seen'] if not fs['global_uncertain'] else None,
                    state=fs['state'],push=fs['push'],relation=relation,
                    live_state=live_state['state'] if live_state else None,
                    live_push=live_state['push'] if live_state else None,
                    live_price_state=live_price['state'] if live_price else None))
            for kind,scale in KINDS:
                for direction in (1,-1):
                    pe=event_list(states['price'],kind,scale,direction)
                    fe=event_list(states[g],kind,scale,direction)
                    if pe and fe:
                        pi,fi=pe[0][0],fe[0][0]
                        uncertain=any(pts[s][j].value is None for s in ('price',g) for j in range(max(pi,fi)+1))
                        orders.append(dict(day=day,symbol=symbol,group=g,kind=kind,scale=scale,
                            direction=direction,price_at=pts['price'][pi].market_at,flow_at=pts[g][fi].market_at,
                            minutes=(fi-pi)*5,censored=uncertain))
                    for i,e in fe:
                        if i<=idx: continue
                        returns={}
                        base=pts['price'][i].value
                        for h in (15,30):
                            j=i+h//5; end=pts['price'][j].value if j<53 else None
                            returns[str(h)]=float((end/base-1)*100) if base and end is not None else None
                        outcomes.append(dict(day=day,symbol=symbol,group=g,kind=kind,scale=scale,
                            direction=direction,at=pts[g][i].market_at,returns=returns))
    def dump(name,obj): (out/name).write_text(json.dumps(obj,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
    summary={'stock_days':len(cohort),'signals':len(signals),'coverage':{},'groups':{}}
    for g in GROUPS:
        summary['coverage'][g]={period:dict(coverage[(g,period)]) for period in ('pre','post')}
        ds=[x for x in details if x['group']==g]; os=[x for x in orders if x['group']==g]
        ev=[x for x in outcomes if x['group']==g]
        counts=Counter((x['state'],x['push']) for x in ds)
        rel=Counter(x['relation']['current'] for x in ds)
        order_summary={}; event_summary={}
        for kind,scale in KINDS:
            key=kind+(':'+scale if scale else '')
            for direction in (1,-1):
                name=key+(':+1' if direction==1 else ':-1')
                oo=[x for x in os if x['kind']==kind and x['scale']==scale and x['direction']==direction]
                valid=[x['minutes'] for x in oo if not x['censored']]
                order_summary[name]=dict(pairs=len(valid),censored=len(oo)-len(valid),
                    flow_first=sum(v<0 for v in valid),price_first=sum(v>0 for v in valid),same=sum(v==0 for v in valid),
                    median_minutes=median(valid) if valid else None)
                ee=[x for x in ev if x['kind']==kind and x['scale']==scale and x['direction']==direction]
                event_summary[name]=dict(events=len(ee),**{str(h):dict(n=len(v),median=median(v) if v else None)
                    for h in (15,30) for v in [[x['returns'][str(h)] for x in ee if x['returns'][str(h)] is not None]]})
        ee=[x for x in ev if x['kind']=='weakening']
        event_summary['weakening']=dict(events=len(ee),**{str(h):dict(n=len(v),median=median(v) if v else None)
            for h in (15,30) for v in [[x['returns'][str(h)] for x in ee if x['returns'][str(h)] is not None]]})
        summary['groups'][g]=dict(at_signal=len(ds),historical_direction= dict(Counter(
            'UNKNOWN' if x['historical_direction'] is None else str(x['historical_direction']) for x in ds)),
            states={str(k):v for k,v in counts.items()},current_relation=dict(rel),
            history_available_by_receipt=sum(x['history_available_by_receipt'] for x in ds),
            live_flow_state_known=sum(x['live_state'] not in (None,'unknown') for x in ds),
            order=order_summary,post_events=event_summary)
        summary['groups'][g]['post_state_points']=dict(post_states[g])
        summary['groups'][g]['upward_restart_price']=dict(restart_checks[g])
    dump('summary.json',summary);dump('signals.json',details);dump('order.json',orders);dump('post_events.json',outcomes)
    print('DONE',len(cohort),len(details),len(orders),len(outcomes))


if __name__=='__main__': main()

