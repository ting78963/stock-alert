"""Read-only audit of raw cumulative trade chains versus saved official quote snapshots.
Does not create minute_proofs or turn a delayed reconciliation into a live signal.
Run with --day YYYY-MM-DD and optional --root (MoneyFlowResearch directory).
"""
import argparse,sqlite3,json,pathlib,collections,datetime
from decimal import Decimal
p=argparse.ArgumentParser(description=__doc__)
p.add_argument('--day', required=True, type=datetime.date.fromisoformat)
p.add_argument('--root', type=pathlib.Path, default=pathlib.Path.home()/'AppData/Local/MoneyFlowResearch')
a=p.parse_args()
root=a.root.resolve(); day=a.day.isoformat()
db=sqlite3.connect((root/'research.sqlite').as_uri()+'?mode=ro',uri=True)
stage=root/'long-policy'/'days'/day.replace('-','')/'stage-control.sqlite'
if not stage.is_file(): stage=root/('controlled-pilot-'+day.replace('-',''))/'stage-control.sqlite'
st=sqlite3.connect(stage.as_uri()+'?mode=ro',uri=True)
def us(t):
 d=datetime.datetime.fromisoformat(t)
 if d.utcoffset() is None: raise ValueError('timezone required')
 x=d-datetime.datetime(1970,1,1,tzinfo=datetime.timezone.utc)
 return (x.days*86400+x.seconds)*1000000+x.microseconds
def time(t): return datetime.datetime.fromtimestamp(t/1e6,datetime.timezone(datetime.timedelta(hours=8))).isoformat(timespec='seconds')
out={}
for symbol,lot in st.execute('select symbol,lot from lots order by symbol'):
 raw={}; conflict=0
 for at,pay in st.execute("select observed,payload from raw_responses where endpoint='stock/intraday/trades' and symbol=? order by observed",(symbol,)):
  for r in json.loads(pay):
   k=str(r['serial'])
   if k=='99999999':continue
   if k in raw:
    conflict+=raw[k][1]!=r
   else:raw[k]=(us(at),r)
 rows=sorted(raw.values(),key=lambda x:(x[1]['volume'],x[1]['time']))
 local={str(r[0]):(us(r[1]),us(r[2]),Decimal(r[3]),r[4],r[5]) for r in db.execute("select serial,traded,observed,price,shares,side from observations where day=? and symbol=? order by revision",(day,symbol))}
 count=volume=0;value=Decimal(0);lasttime=0;prefix={};raw_mismatch=0;max_recv=0;valid=not conflict and not db.execute('select 1 from observations where day=? and symbol=? and revision>0 limit 1',(day,symbol)).fetchone()
 for at,r in rows:
  count+=1;volume+=r['size'];value+=Decimal(str(r['price']))*r['size']*lot
  k=str(r['serial']);l=local.get(k)
  valid=valid and volume==r['volume'] and r['time']>=lasttime and at>=r['time'] and l is not None and l[:4]==(r['time'],at,Decimal(str(r['price'])),r['size']*lot)
  if not l or l[:4]!=(r['time'],at,Decimal(str(r['price'])),r['size']*lot):raw_mismatch+=1
  max_recv=max(max_recv,at);lasttime=r['time']
  prefix[k]=(count,volume,value,lasttime,max_recv,valid)
 matches=[]; stats=collections.Counter()
 for at,pay in st.execute("select observed,payload from raw_responses where endpoint='stock/intraday/quote' and symbol=? order by observed",(symbol,)):
  stats['quotes']+=1;q=json.loads(pay)
  if q.get('symbol')!=symbol or q.get('date')!=day:continue
  t=q.get('total',{});last=q.get('lastTrade',{});k=str(last.get('serial'));p=prefix.get(k)
  if not p:continue
  stats['last_serial_found']+=1
  n,v,val,mt,ready,ok=p;recv=us(at)
  if n==t.get('transaction'):stats['count_match']+=1
  if v==t.get('tradeVolume'):stats['volume_match']+=1
  if val==Decimal(str(t.get('tradeValue','NaN'))):stats['value_match']+=1
  if mt==t.get('time')==last.get('time'):stats['time_match']+=1
  if (ok and n==t.get('transaction') and v==t.get('tradeVolume') and val==Decimal(str(t.get('tradeValue','NaN'))) and mt==t.get('time')==last.get('time') and mt<=recv and ready<=recv):
   stats['prefix_independent_snapshot_match_asof']+=1; matches.append((mt,recv))
  elif (ok and n==t.get('transaction') and v==t.get('tradeVolume') and mt==t.get('time')==last.get('time') and mt<=recv and ready<=recv):
   stats['prefix_count_volume_time_match_asof']+=1
 start=us(day+'T09:00:00+08:00')
 delays=[]
 for i in range(1,54):
  end=start+i*300*1000000
  possible=[recv for mt,recv in matches if mt>=end]
  if possible:delays.append(round((min(possible)-end)/1000000,3))
 out[symbol]={'raw_unique':len(raw),'local_unique':len(local),'raw_conflicts':conflict,'raw_local_mismatch':raw_mismatch,'full_volume_chain':bool(valid),'quote_checks':dict(stats),'windows_later_prefix_corroborated':len(delays),'windows_match_at_end':sum(d<=0 for d in delays),'first_match':time(matches[0][1]) if matches else None,'last_match':time(matches[-1][1]) if matches else None,'delay_min_median_max_seconds':[min(delays),sorted(delays)[len(delays)//2],max(delays)] if delays else []}
print(json.dumps(out,ensure_ascii=True,indent=2))
db.close();st.close()
