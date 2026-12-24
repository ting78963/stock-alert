"""Issue 120: extend saved round-two events with price ordering and matched windows."""
import argparse
import json
import sys
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from statistics import median

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'flow_trend_round2_20261224'))
from study import historical, GROUPS, SERIES, replay, Point, dt, ro


def transitions(states):
    """Existing E′ push changes, allowing pauses and resetting at UNKNOWN."""
    last=0; down=None
    out=[]
    for i,st in enumerate(states):
        if st['state']=='unknown':
            last=0; down=None
        elif st['push']:
            if st['push']==-1 and last==1: down=i
            last=st['push']
        out.append((last,down))
    return out


def window(prices, weak, i, h):
    j=i+h//5
    if j>=len(prices) or any(p.value is None for p in prices[i:j+1]):
        return None
    vals=[p.value for p in prices[i:j+1]]
    base=peak=vals[0]
    if base<=0: return None
    giveback=Decimal(0)
    for value in vals:
        peak=max(peak,value)
        giveback=max(giveback,(peak-max(value,base))/base*100)
    return dict(ret=float((vals[-1]/base-1)*100),giveback=float(giveback),
                price_weak=any(weak[k][1]==k for k in range(i+1,j+1)))


def stats(rows):
    result={}
    for h in (15,30):
        vals=[r['windows'][str(h)] for r in rows if r['windows'][str(h)] is not None]
        result[str(h)]=dict(n=len(vals),median_return=median(v['ret'] for v in vals) if vals else None,
            median_max_giveback=median(v['giveback'] for v in vals) if vals else None,
            max_giveback=max(v['giveback'] for v in vals) if vals else None,
            price_weak_fraction=sum(v['price_weak'] for v in vals)/len(vals) if vals else None)
    return dict(events=len(rows),stock_days=len({(r['day'],r['symbol']) for r in rows}),**result)


def first(rows, by_day):
    seen=set(); out=[]
    for r in sorted(rows,key=lambda r:r['at']):
        key=(r['day'],r['symbol']) if by_day else r['symbol']
        if key not in seen: seen.add(key); out.append(r)
    return out


def augment(out,summary):
    rows=json.loads((out/'events.json').read_text(encoding='utf-8'))
    matches=json.loads((out/'matches.json').read_text(encoding='utf-8'))
    for g in GROUPS:
        for kind,cat in summary[g]['categories'].items():
            subset=[r for r in rows if r['group']==g and r['kind']==kind]
            cat['all']=stats(subset)
            cat['first_stock_day']=stats(first(subset,True))
            cat['first_ticker']=stats(first(subset,False))
        flow=[r for r in rows if r['group']==g and r['kind'] in ('flow_first','price_first','price_first_pre_signal','simultaneous','unknown')]
        for label,by_day in (('stock_day',True),('ticker',False)):
            selected=first(flow,by_day)
            summary[g]['first_weakening_'+label]={k:stats([r for r in selected if r['kind']==k])
                for k in sorted({r['kind'] for r in selected})}
            keys={(r['day'],r['symbol'],r['at']) for r in selected}
            subset=[m for m in matches if m['case']['group']==g and
                (m['case']['day'],m['case']['symbol'],m['case']['at']) in keys]
            paired={}
            for h in ('15','30'):
                pairs=[(m['case']['windows'][h],m['control']['windows'][h]) for m in subset
                    if m['case']['windows'][h] is not None and m['control']['windows'][h] is not None]
                paired[h]=dict(n=len(pairs),
                    median_return_difference=median(a['ret']-b['ret'] for a,b in pairs) if pairs else None,
                    median_giveback_difference=median(a['giveback']-b['giveback'] for a,b in pairs) if pairs else None)
            summary[g]['paired_first_weakening_'+label]=paired
    return summary


def main():
    p=argparse.ArgumentParser()
    for arg in ('db','source','round2','live','out'): p.add_argument('--'+arg,required=True)
    a=p.parse_args();sys.path.insert(0,a.source)
    import money_flow_xq_v1 as xq
    source=Path(a.round2); out=Path(a.out);out.mkdir(parents=True,exist_ok=True)
    def read(path): return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    saved=read(source/'post_events.json'); signals=read(source/'signals.json')
    live_rows=read(a.live)
    target=defaultdict(set)
    for e in saved:
        if e['kind']=='weakening':
            target[(e['day'],e['symbol'],e['group'])].add(dt(e['at']))
    cohort={(s['day'],s['symbol']):dt(s['signal']) for s in signals}
    with closing(ro(a.db)) as c:
        receipts={(d,s):max(dt(v) for v in (r,pub) if v) for d,s,r,pub in c.execute(
            "SELECT trade_day,symbol,received_at,published_at FROM events WHERE kind='signal' AND source='B' AND trade_day BETWEEN '2026-12-22' AND '2026-12-24' ORDER BY received_at")}
    live=defaultdict(list)
    for r in live_rows:
        live[(r['day'],r['symbol'],r['series'])].append(Point(dt(r['market_at']),dt(r['available_at']),
            Decimal(r['value']) if r['value'] is not None else None,r['quality'],
            dt(r.get('source_market_at')),dt(r.get('source_available_at'))))
    rows=[]; matches=[]; orders=[]
    for (day,symbol),signal in sorted(cohort.items()):
        # Round two did not persist all price/flow states. Recover only these
        # grid states and prices through its unchanged historical adapter.
        pts,_=historical(a.db,xq,symbol,day)
        states={s:replay(pts[s],causal=False) for s in SERIES}
        trans={s:transitions(states[s]) for s in SERIES}
        live_states={s:replay(live[(day,symbol,s)],causal=True) for s in SERIES
                     if (day,symbol,s) in live}
        live_trans={s:transitions(v) for s,v in live_states.items()}
        times=[q.market_at for q in pts['price']]
        def record(g,i,kind):
            causal=False; verified=False
            if g in live_trans and 'price' in live_trans and i<len(live_trans[g]) and i<len(live_trans['price']):
                causal=bool(receipts.get((day,symbol)) and receipts[(day,symbol)]<=times[i]
                    and live_states[g][i]['state']!='unknown' and live_states['price'][i]['state']!='unknown')
                if causal:
                    fw=live_trans[g][i][1]==i
                    pw=live_trans['price'][i][1]==i
                    lp,ld=live_trans['price'][i]; lf,_=live_trans[g][i]
                    verified=(fw and lp==1 if kind=='flow_first' else fw and pw if kind in ('simultaneous','price_simultaneous')
                        else pw and lf==1 if kind=='price_only' else fw and lp==-1 and ld is not None and ld<i
                        if kind in ('price_first','price_first_pre_signal') else lf==1 and lp==1 if kind=='control' else False)
            return dict(day=day,symbol=symbol,group=g,at=times[i].isoformat(),kind=kind,
                live_grid_available=causal,live_event_verified=verified,
                windows={str(h):window(pts['price'],trans['price'],i,h) for h in (15,30)})
        for g in GROUPS:
            wanted=target[(day,symbol,g)]
            indices=[i for i,t in enumerate(times) if t in wanted]
            assert len(indices)==len(wanted), (day,symbol,g,'missing saved event')
            for i in indices:
                assert trans[g][i][1]==i, (day,symbol,g,'state mismatch')
                pl,pd=trans['price'][i]
                if states['price'][i]['state']=='unknown' or not pl:
                    kind='unknown'
                elif pd==i: kind='simultaneous'
                elif pl==-1 and pd is not None: kind='price_first_pre_signal' if times[pd]<=signal else 'price_first'
                elif pl==1: kind='flow_first'
                else: kind='unknown'
                row=record(g,i,kind);rows.append(row)
                if kind in ('price_first','price_first_pre_signal'):
                    orders.append(dict(group=g,kind=kind,minutes=(i-pd)*5))
                elif kind=='simultaneous':
                    orders.append(dict(group=g,kind=kind,minutes=0))
                elif kind=='flow_first':
                    next_down=None; gap=False
                    for j in range(i+1,len(times)):
                        if states['price'][j]['state']=='unknown': gap=True;break
                        if trans['price'][j][1]==j: next_down=j;break
                    orders.append(dict(group=g,kind='flow_first' if next_down is not None else
                        'no_price_weak_censored' if gap else 'no_price_weak_to_close',
                        minutes=(i-next_down)*5 if next_down is not None else None))
                    # Match only an earlier, post-signal grid with the same
                    # current price state and no flow weakening yet.
                    sigstate=lambda k:(states['price'][k]['state'],states['price'][k]['push'],states['price'][k]['recurrent'])
                    candidates=[k for k in range(i) if times[k]>signal and sigstate(k)==sigstate(i)
                        and trans['price'][k][0]==1 and trans[g][k][0]==1
                        and not any(times[m] in wanted for m in range(k+1))]
                    if candidates:
                        k=candidates[-1]; control=record(g,k,'control')
                        matches.append(dict(case=row,control=control))
            # Price-only/simultaneous origins are selected at price weakening.
            for i,st in enumerate(states['price']):
                if times[i]<=signal or trans['price'][i][1]!=i: continue
                fl,fd=trans[g][i]
                if fd==i: rows.append(record(g,i,'price_simultaneous'))
                elif fl==1 and st['state']!='unknown': rows.append(record(g,i,'price_only'))
    summary={}
    for g in GROUPS:
        rr=[r for r in rows if r['group']==g]
        oo=[r for r in orders if r['group']==g]
        mm=[m for m in matches if m['case']['group']==g]
        categories={}
        for kind in sorted({r['kind'] for r in rr}):
            subset=[r for r in rr if r['kind']==kind]
            categories[kind]=dict(all=stats(subset),first_stock_day=stats(first(subset,True)),
                first_ticker=stats(first(subset,False)),
                live_grid_available=sum(r['live_grid_available'] for r in subset),
                live_event_verified=sum(r['live_event_verified'] for r in subset))
        def pair_stats(selected):
          paired={}
          for h in ('15','30'):
            pairs=[(m['case']['windows'][h],m['control']['windows'][h]) for m in selected
                   if m['case']['windows'][h] is not None and m['control']['windows'][h] is not None]
            paired[h]=dict(n=len(pairs),median_return_difference=median(a['ret']-b['ret'] for a,b in pairs) if pairs else None,
                median_giveback_difference=median(a['giveback']-b['giveback'] for a,b in pairs) if pairs else None,
                case_price_weak_fraction=sum(a['price_weak'] for a,b in pairs)/len(pairs) if pairs else None,
                control_price_weak_fraction=sum(b['price_weak'] for a,b in pairs)/len(pairs) if pairs else None)
          return paired
        paired=pair_stats(mm)
        def first_matches(by_day):
            lookup={(m['case']['day'],m['case']['symbol'],m['case']['at']):m for m in mm}
            return [lookup[(r['day'],r['symbol'],r['at'])] for r in first([m['case'] for m in mm],by_day)]
        summary[g]=dict(order_counts=dict(Counter(o['kind'] for o in oo)),
            order_minutes={k:median(v) for k in sorted({o['kind'] for o in oo})
                if (v:=[o['minutes'] for o in oo if o['kind']==k and o['minutes'] is not None])},
            categories=categories,matched_controls=len(mm),paired=paired,
            paired_first_stock_day=pair_stats(first_matches(True)),paired_first_ticker=pair_stats(first_matches(False)))
    for name,obj in [('summary.json',summary),('events.json',rows),('matches.json',matches),('order.json',orders)]:
        (out/name).write_text(json.dumps(obj,ensure_ascii=False,indent=2),encoding='utf-8')
    (out/'summary.json').write_text(json.dumps(augment(out,summary),ensure_ascii=False,indent=2),encoding='utf-8')
    print('DONE',len(cohort),len(rows),len(matches))


if __name__=='__main__':main()

