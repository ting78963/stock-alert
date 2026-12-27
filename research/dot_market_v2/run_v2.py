"""Exploratory accelerated historical market. Never a forward performance ledger."""
import sys, json, sqlite3, heapq, itertools, hashlib, zoneinfo, argparse
from pathlib import Path
from datetime import datetime, timedelta, timezone
from collections import Counter, deque
from fractions import Fraction

# Taiwan has UTC+08:00 throughout this 2026 sample; Windows may lack tzdata.
old_zoneinfo=zoneinfo.ZoneInfo
zoneinfo.ZoneInfo=lambda key: timezone(timedelta(hours=8)) if key=="Asia/Taipei" else old_zoneinfo(key)
TPE=timezone(timedelta(hours=8)); UTC=timezone.utc
ROOT=Path(__file__).resolve().parent
RESEARCH=ROOT.parent
sys.path[:0]=[str(RESEARCH),str(RESEARCH/'dot_surface_adapter_20261225'),str(RESEARCH/'dot_daily_proxy_20261225')]
from money_flow_dual_accounts_v1 import DualAccounts
from surface_dot_adapter import read_signals,read_trades,UNKNOWN
from daily_proxy import Sessions,d0_print,cents
from strategy_v2 import RULES,fingerprint,screen,dota_entry,dota_manage,hamilton_screen,hamilton_instruction

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--surface-db',required=True)
parser.add_argument('--source',action='append',required=True,help='directory containing daily_ohlcv.json')
parser.add_argument('--days',nargs='+',required=True,help='observed session dates in order')
parser.add_argument('--output',required=True,help='new isolated output directory')
parser.add_argument('--index',action='append',required=True,help='TAIEX JSON, list or rows object')
parser.add_argument('--hamilton-reviews',help='operator-supplied Hamilton decisions JSON')
args=parser.parse_args()
DB=str(Path(args.surface_db).resolve())
DAYS=args.days
if DAYS!=sorted(set(DAYS)): raise ValueError('dates must be unique and increasing')
for d in DAYS: datetime.fromisoformat(d)
CAPITAL=100000000
COST=dict(version='exploratory-assumption-v1',buy_bps=15,sell_bps=45,minimum_cents=2000)
CONFIG=dict(version='dot-market-v2-exploration',capital_cents=CAPITAL,cost_policy=COST,
            rules=RULES,policy_sha256=fingerprint(),
            status='EXPLORATORY_ASSUMPTIONS_NOT_APPROVED_OR_HISTORICALLY_SEALED')
def stamp(t):
    return datetime.fromisoformat(t).astimezone(UTC).isoformat(timespec='microseconds') if isinstance(t,str) else t.astimezone(UTC).isoformat(timespec='microseconds')
def local_day(t):return t.astimezone(TPE).date().isoformat()
def at(day,clock):return datetime.fromisoformat(day+'T'+clock+'+08:00').astimezone(UTC)
def money(v):return cents(v)
def cost(amount,action):
    return max(COST['minimum_cents'],(amount*COST['buy_bps' if action=='BUY' else 'sell_bps']+9999)//10000)

sources=[Path(p).resolve() for p in args.source]
bars={}
for src in sources:
    for b in json.loads((src/'daily_ohlcv.json').read_text(encoding='utf8')):
        key=(b['symbol'],b['day'])
        if key in bars and bars[key]!=b:raise ValueError('conflicting daily bar')
        bars[key]=b
index={}
for f in args.index:
    obj=json.loads(Path(f).read_text(encoding='utf-8-sig'))
    for row in (obj['rows'] if isinstance(obj,dict) else obj):
        if row['date'] in index and index[row['date']]!=row['close']:raise ValueError('conflicting index')
        index[row['date']]=row['close']
reviews=json.loads(Path(args.hamilton_reviews).read_text(encoding='utf8')) if args.hamilton_reviews else []
def history(sym):return [b for (s,d),b in bars.items() if s==sym]
def market_up(day):
    past=sorted(d for d in index if d<day)
    return None if len(past)<2 else index[past[-1]]>index[past[-2]]
signals=[s for s in read_signals(DB) if s.get('source')=='B' and s.get('trade_day') in DAYS]
source=sqlite3.connect(Path(DB).as_uri()+'?mode=ro',uri=True)
source.execute('PRAGMA query_only=ON')
contexts={r[0]:json.loads(r[1] or '{}') for r in source.execute("SELECT event_id,context_json FROM events WHERE kind='signal' AND source='B'")}
source.close()
cal=Sessions([dict(day=d,open_at=d+'T09:00:00+08:00',close_at=d+'T13:30:00+08:00') for d in DAYS],
             evidence_ref='observed_sessions_exploration_only',complete=False)
out=Path(args.output).resolve()
if (out/'dot-dual-offline-v1.sqlite3').exists():raise ValueError('use a fresh output directory; existing run preserved')
out.mkdir(parents=True,exist_ok=True)
accounts=DualAccounts(capital_cents=CAPITAL,research_dir=out)
db=accounts._db
db.executescript("""
CREATE TABLE exploration_config (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE exploration_journal (seq INTEGER PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE exploration_marks (account TEXT, day TEXT, payload TEXT NOT NULL, PRIMARY KEY(account,day));
""")
db.execute('INSERT INTO exploration_config VALUES (?,?)',('config',json.dumps(CONFIG,ensure_ascii=False,sort_keys=True)))
db.execute('INSERT INTO exploration_config VALUES (?,?)',('config_sha256',hashlib.sha256(json.dumps(CONFIG,sort_keys=True,separators=(',',':')).encode()).hexdigest()))
input_manifest=dict(days=DAYS, surface_signals_sha256=hashlib.sha256(
    json.dumps(signals,sort_keys=True,default=str).encode()).hexdigest(),
    daily_sources_sha256=[hashlib.sha256((src/'daily_ohlcv.json').read_bytes()).hexdigest() for src in sources],
    code_sha256={name:hashlib.sha256((ROOT/name).read_bytes()).hexdigest()
                 for name in ('run_v2.py','strategy_v2.py')},
    historical_commitment='UNKNOWN; hashes identify this run only')
db.execute('INSERT INTO exploration_config VALUES (?,?)',('input_manifest',json.dumps(input_manifest,sort_keys=True)))
db.commit()
queue=[];counter=itertools.count()
def push(t,kind,payload,priority=1):
    heapq.heappush(queue,(t,priority,next(counter),kind,payload))
def journal(kind,**data):
    db.execute('INSERT INTO exploration_journal(payload) VALUES (?)',(json.dumps(dict(kind=kind,**data),ensure_ascii=False,default=str),))
def decision(account,ident,t,symbol,action,qty,reason,mode,signal_id):
    payload=dict(exploratory_only=True,reason=reason,mode=mode,signal_id=signal_id,
                 strategy_version=CONFIG['version'] if account=='DOTA' else 'Hamilton-screen-v1',
                 cost_policy=COST,availability_verified=False)
    db.execute('INSERT INTO paper_decisions VALUES (?,?,?,?,?,?,?,?)',
        (account,ident,stamp(t),symbol,action,qty,json.dumps(payload,ensure_ascii=False),json.dumps(payload,ensure_ascii=False)))
    if action=='SKIP':
        db.execute('INSERT INTO paper_results VALUES (?,?,?,?,?)',(account,ident,stamp(t),'NO_TRADE',
            json.dumps(dict(symbol=symbol,reason=reason,exploratory_only=True),ensure_ascii=False)))
    return ident
def result(account,ident,t,symbol,action,qty,price,model,proof):
    status='UNKNOWN_OR_UNFILLED'
    detail=dict(symbol=symbol,exploratory_only=True,model=model,source_evidence=proof,
                source_available_at='UNKNOWN',cost_model_version=COST['version'])
    if price is not None:
        amount=price*qty;fee=cost(amount,action);state=accounts.state(account)
        cash=(-amount if action=='BUY' else amount)-fee
        change=qty if action=='BUY' else -qty
        status=('REJECTED_CAPITAL' if state['cash_cents']+cash<0 else
                'REJECTED_POSITION' if state['positions'].get(symbol,0)+change<0 else 'SIMULATED_FILL')
        detail.update(price_cents=price,shares=qty,cost_cents=fee)
        if status=='SIMULATED_FILL':detail.update(cash_delta_cents=cash,share_delta=change)
    db.execute('INSERT INTO paper_results VALUES (?,?,?,?,?)',
               (account,ident,stamp(t),status,json.dumps(detail,ensure_ascii=False)))
    journal('proxy_result',account=account,id=ident,time=stamp(t),status=status,detail=detail)
    return status
pending={}; anchors={}; outcomes={}; marks=[]; skips=Counter()
for s in signals:
    day=s['trade_day'];sym=s['symbol'];sid=s['id']
    if s['available_at']==UNKNOWN:
        skips['unknown_signal_time']+=1;continue
    t=datetime.fromisoformat(s['available_at'])+timedelta(microseconds=1)
    context=contexts.get(sid.removeprefix('signal:'),{})
    rec=context.get('recognition_price')
    try:rec_cents=money(rec) if rec is not None else None
    except (ValueError,TypeError):rec_cents=None
    proxy=None
    if at(day,'09:00:00')<=t<at(day,'13:30:00'):
        trades=list(read_trades(DB,day,sym))
        p=d0_print(dict(at=t.isoformat(),symbol=sym,shares=RULES['lot']),trades,
                   sessions=cal,as_of=stamp(at(day,'13:30:00')),audit_unverified=True)
        if p['status']=='HISTORICAL_PROXY_ONLY':
            tr=next((v for v in trades if v['id']==p['observation_id']),None)
            if tr and tr['shares']>=RULES['lot']:
                proxy=p
    push(t,'signal',dict(day=day,symbol=sym,sid=sid,recognition=rec_cents,proxy=proxy))
for review in reviews:
    try:
        t=datetime.fromisoformat(review['available_at'])
        if t.utcoffset() is not None:push(t,'hamilton_review',review,1)
    except (KeyError,ValueError,TypeError):pass
for day in DAYS:
    push(at(day,'13:00:00'),'manage',day,2)
    push(at(day,'13:30:00'),'expire',day,4)
    push(at(day,'23:59:59'),'mark',day,5)

while queue:
    t,_,__,kind,p=heapq.heappop(queue)
    if kind=='signal':
        day=p['day'];sym=p['symbol'];sid=p['sid']
        px=None if p['recognition'] is None else Fraction(p['recognition'],100)
        sc=screen(history(sym),day,px)
        hs=hamilton_screen(sc)
        journal('screen',signal_id=sid,day=day,at=stamp(t),symbol=sym,
                hamilton=hs,features=sc,availability='UNKNOWN')
        decision('DOTB',sid,t,sym,'SKIP',0,
                 'Hamilton 人工風險與壓力判斷待確認' if hs['status']=='REVIEW_REQUIRED' else
                 'Hamilton 均線條件未通過或資料不足','D0',sid)
        state=accounts.state('DOTA')
        reserved={s for (a,s) in pending if a=='DOTA'}
        up=market_up(day)
        cap=RULES['max_symbols'] if up else RULES['market_down_slots']
        action,n,reason=dota_entry(sc,px,up)
        if not at(day,'09:00:00')<=t<at(day,'13:30:00'):action,n,reason='SKIP',0,'收件不在觀測交易時段'
        elif sym in state['positions'] or sym in reserved:action,n,reason='SKIP',0,'已有持股或待處理決策'
        elif len(set(state['positions'])|reserved)>=cap:action,n,reason='SKIP',0,'達探索部位上限'
        ident=decision('DOTA',sid,t,sym,action,n,reason,'D0_PRINT',sid)
        if action=='SKIP':continue
        pending[('DOTA',sym)]=dict(id=ident,day=day,signal_id=sid,action=action,qty=n)
        anchors[sym]=dict(day=day,sid=sid,recognition=p['recognition'],entry_price=None)
        proxy=p['proxy']
        if proxy:
            push(datetime.fromisoformat(proxy['available_at']),'d0_result',
                 dict(account='DOTA',symbol=sym,id=ident,price=proxy['price_cents'],qty=n,
                 proof=dict(observation_id=proxy['observation_id'],market_at=proxy['market_at'],origin='UNKNOWN')),0)
    elif kind=='d0_result':
        account=p['account'];sym=p['symbol'];old=pending.get((account,sym))
        if not old or old['id']!=p['id']:continue
        st=result(account,p['id'],t,sym,'BUY',p['qty'],p['price'],'historical_print_proxy',p['proof'])
        pending.pop((account,sym))
        if account=='DOTA':
            if st=='SIMULATED_FILL':anchors[sym]['entry_price']=p['price']
            else:anchors.pop(sym,None)
    elif kind=='manage':
        day=p;state=accounts.state('DOTA')
        for sym,qty in sorted(state['positions'].items()):
            if ('DOTA',sym) in pending:continue
            a=anchors[sym]
            action,n,reason=dota_manage(history(sym),day,qty)
            ident='manage:'+day+':'+sym
            decision('DOTA',ident,t,sym,action,n,reason,'PRE_CLOSE',a['sid'])
            if action!='SKIP':
                pending[('DOTA',sym)]=dict(id=ident,day=day,signal_id=a['sid'],action=action,qty=n)
                push(at(day,'13:30:00'),'daily_result',
                     dict(account='DOTA',symbol=sym,id=ident,action=action,qty=n,day=day),0)
    elif kind=='hamilton_review':
        review=p;sid=review['signal_id'];sig=next((x for x in signals if x['id']==sid),None)
        if not sig or sig['available_at']==UNKNOWN:continue
        day=local_day(t);sym=sig['symbol'];ident='review:'+sid+':'+stamp(t)
        instruction=hamilton_instruction(review,sid,stamp(t))
        context=contexts.get(sid.removeprefix('signal:'),{})
        sc=screen(history(sym),day,context.get('recognition_price')) if day==sig['trade_day'] else None
        if not instruction or t<=datetime.fromisoformat(sig['available_at']) or not at(day,'09:00:00')<=t<at(day,'13:30:00'):
            continue
        action,n,reason=instruction
        if action=='BUY' and day==sig['trade_day'] and (not sc or sc['status']!='PASS'):
            action,n,reason='SKIP',0,'Hamilton 均線必要條件未通過'
        if (('DOTB',sym) in pending or (action=='SELL' and accounts.state('DOTB')['positions'].get(sym,0)<n)):
            action,n,reason='SKIP',0,'持股不足或已有待處理決策'
        if day!=sig['trade_day'] and action=='BUY' and sym not in accounts.state('DOTB')['positions']:
            action,n,reason='SKIP',0,'缺少原有持股的加碼依據'
        decision('DOTB',ident,t,sym,action,n,reason,'HAMILTON_REVIEW',sid)
        if action=='SKIP':continue
        pending[('DOTB',sym)]=dict(id=ident,day=day,signal_id=sid,action=action,qty=n)
        if day==sig['trade_day'] and action=='BUY':
            trades=list(read_trades(DB,day,sym))
            px=d0_print(dict(at=stamp(t),symbol=sym,shares=n),trades,sessions=cal,
                        as_of=stamp(at(day,'13:30:00')),audit_unverified=True)
            if px['status']=='HISTORICAL_PROXY_ONLY':
                tr=next((v for v in trades if v['id']==px['observation_id']),None)
                if tr and tr['shares']>=n:
                    push(datetime.fromisoformat(px['available_at']),'d0_result',
                         dict(account='DOTB',symbol=sym,id=ident,price=px['price_cents'],qty=n,
                         proof=dict(observation_id=px['observation_id'],market_at=px['market_at'],origin='UNKNOWN')),0)
        elif review.get('mode')=='PRE_CLOSE':
            push(at(day,'13:30:00'),'daily_result',dict(account='DOTB',symbol=sym,id=ident,action=action,qty=n,day=day),0)
    elif kind=='daily_result':
        account=p['account'];sym=p['symbol'];bar=bars.get((sym,p['day']))
        price=money(bar['close']) if bar else None
        result(account,p['id'],t,sym,p['action'],p['qty'],price,'reconstructed_close_proxy',
               dict(symbol=sym,day=p['day'],source='daily_ohlcv',historical_availability='UNKNOWN'))
        pending.pop((account,sym),None)
        if account=='DOTA' and not accounts.state(account)['positions'].get(sym):anchors.pop(sym,None)
    elif kind=='expire':
        for (account,sym),v in list(pending.items()):
            if v['day']==p:
                result(account,v['id'],t,sym,v['action'],v['qty'],None,'unobserved_print',dict(status='UNKNOWN'))
                pending.pop((account,sym));
                if account=='DOTA':anchors.pop(sym,None)
    elif kind=='mark':
        for account in ('DOTA','DOTB'):
            state=accounts.state(account)
            missing=[sym for sym in state['positions'] if (sym,p) not in bars]
            value=None if missing else sum(money(bars[(sym,p)]['close'])*q for sym,q in state['positions'].items())
            mark=dict(day=p,account=account,cash_cents=state['cash_cents'],positions=state['positions'],
                      market_value_cents=value,equity_cents=None if value is None else state['cash_cents']+value,
                      missing_marks=missing,valuation='retrospective_close_proxy; availability UNKNOWN')
            db.execute('INSERT INTO exploration_marks VALUES (?,?,?)',(account,p,json.dumps(mark,ensure_ascii=False)))
            marks.append(mark)
    db.commit()
def metrics(account):
    lots={};closed=[];fills=Counter()
    for row in db.execute("""SELECT d.symbol,d.action,r.detail FROM paper_results r JOIN paper_decisions d
     ON r.account=d.account AND r.id=d.id WHERE r.account=? AND r.status='SIMULATED_FILL' ORDER BY r.at,r.id""",(account,)):
        sym,action,raw=row;v=json.loads(raw);fills[action]+=1
        qty=v['shares'];price=v['price_cents'];fee=v['cost_cents'];q=lots.setdefault(sym,deque())
        if action=='BUY':q.append([qty,Fraction(price*qty+fee,qty)])
        else:
            remaining=qty;basis=Fraction(0)
            while remaining:
                n=min(remaining,q[0][0]);basis+=n*q[0][1];q[0][0]-=n;remaining-=n
                if not q[0][0]:q.popleft()
            closed.append(Fraction(price*qty-fee)-basis)
    equities=[CAPITAL]+[m['equity_cents'] for m in marks if m['account']==account and m['equity_cents'] is not None]
    peak=equities[0];drawdown=Fraction(0)
    for e in equities:
        peak=max(peak,e);drawdown=max(drawdown,Fraction(peak-e,peak))
    wins=[x for x in closed if x>0];losses=[x for x in closed if x<0]
    avg=lambda x:round(sum(x)/len(x)) if x else None
    last=next(m for m in reversed(marks) if m['account']==account)
    realized=accounts.performance(account)['realized_net_cents']
    return dict(initial_cents=CAPITAL,final=last,realized_net_cents=realized,
        unrealized_proxy_cents=None if last['equity_cents'] is None else last['equity_cents']-CAPITAL-realized,
        fill_counts=dict(fills),closed_sell_events=len(closed),win_rate=None if not closed else len(wins)/len(closed),
        average_win_cents=avg(wins),average_loss_cents=avg(losses),max_daily_proxy_drawdown=float(drawdown),
        capital_use=None if not last['equity_cents'] else last['market_value_cents']/last['equity_cents'])
report=dict(status='EXPLORATORY_ONLY',config=CONFIG,signal_count=len(signals),days=DAYS,
    source_limits=['Historical daily availability UNKNOWN','No independently verified historical seal or complete calendar',
                   'D0 print origin and liquidity UNKNOWN','Hamilton manual reviews are operator supplied'],
    accounts={a:metrics(a) for a in ('DOTA','DOTB')},daily_marks=marks,
    results=dict((f'{a}:{s}',n) for a,s,n in db.execute(
       'SELECT account,status,count(*) FROM paper_results GROUP BY account,status')),
    experience=dict(DOTA='Review after this frozen run; changes require a new version.',
                    DOTB='Review discretionary decisions with Hamilton; core changes require approval.'),
    pending=list(pending.keys()))
for account in ('DOTA','DOTB'):
    st=accounts.state(account)
    assert st['cash_cents']>=0 and all(q>0 for q in st['positions'].values())
assert not pending
db.commit()
(out/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
accounts.close()
print(json.dumps({k:report[k] for k in ('status','signal_count','accounts','results')},ensure_ascii=False))


