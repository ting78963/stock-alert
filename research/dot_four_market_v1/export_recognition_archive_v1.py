import json,glob,hashlib,sqlite3,gzip,sys
from pathlib import Path
import argparse
p=argparse.ArgumentParser(description="Private read-only archive export")
p.add_argument("--archive-root",required=True);p.add_argument("--daily-db",required=True)
a=p.parse_args()
b=Path(a.archive_root)
def read(p):
 raw=Path(p).read_bytes()
 return json.loads(raw),hashlib.sha256(raw).hexdigest()
rows=[]; f15={}; vrows={}
for p in glob.glob(str(b/'f15_eod/trajectory_v1/*/*.json')):
 try:
  x,h=read(p);i=x['identity'];k=(i['date'],str(i['stock_id']).zfill(4),i.get('signal_class'),str(i.get('recognition_time',''))[:5])
  anchor=x.get('causal_anchor',{}).get('recognition_price')
  raw_time=str(i.get('recognition_time',''))[:5]
  has_minute=any(z.get('minute')==raw_time for z in x.get('trajectory_raw_1m',[]) if isinstance(z,dict))
  f15[k]=(h,x.get('built_at_taipei'),anchor,'F15_T0_MINUTE_CLOSE' if has_minute else 'F15_FROZEN_EARLY')
 except (KeyError,ValueError,TypeError):pass
for p in glob.glob(str(b/'b_live_runner_v2_p1/*/*/*signal_event.json')):
 x,h=read(p)
 if x.get('line_sent') is not True:continue
 day=x.get('date');sym=str(x.get('stock_id','')).zfill(4);cls=x.get('signal_class')
 if not day or not sym or cls not in ('P1','A','B','C'):continue
 rt=x.get('recognition_time');f=f15.get((day,sym,cls,str(rt)[:5]),(None,None,None,None))
 rows.append(dict(day=day,symbol=sym,kind=cls,status='FORMAL',time=rt,price=x.get('recognition_price'),
    published=x.get('line_sent_at_utc'),dry_run=x.get('dry_run'),source='B_ARCHIVE',sha256=h,f15_sha256=f[0],f15_built_at=f[1],f15_proxy_price=f[2],f15_price_basis=f[3]))
for p in glob.glob(str(b/'f15_eod/*.json')):
 try:
  x,h=read(p)
  if not isinstance(x,dict) or not isinstance(x.get('rows'),list):continue
  for r in x['rows']:
   if not isinstance(r,dict):continue
   cls=r.get('signal_class') or r.get('class') or r.get('type')
   sym=r.get('stock_id') or r.get('symbol')
   if cls=='VCP' and sym:vrows[(x.get('date'),str(sym).zfill(4))]=(r,h)
 except (KeyError,ValueError,TypeError):pass
for p in glob.glob(str(b/'vcp_b_line/*.json')):
 x,h=read(p)
 for key,ok in x.items():
  if ok is not True or '|' not in key:continue
  day,sym=key.split('|',1);v=vrows.get((day,sym),({},None))[0]
  rows.append(dict(day=day,symbol=sym,kind='VCP',status='FORMAL',time=v.get('recognition_time') or v.get('time'),
    price=v.get('recognition_price') or v.get('price'),published=v.get('line_sent_at_utc'),source='V_INDEX',sha256=h))
for (day,sym),(v,h) in vrows.items():
 if any(z['day']==day and z['symbol']==sym and z['kind']=='VCP' and z['status']=='FORMAL' for z in rows):continue
 rows.append(dict(day=day,symbol=sym,kind='VCP',status='FORMAL',time=v.get('recognition_time') or v.get('time'),
    price=v.get('recognition_price') or v.get('price'),published=v.get('line_sent_at_utc'),source='F15_VCP_REPORT',sha256=h))
for p in glob.glob(str(b/'vcp_breakout_suppressed/*.json')):
 x,h=read(p)
 for key,v in x.items():
  if not isinstance(v,dict):continue
  day=v.get('date');sym=str(v.get('stock_id','')).zfill(4)
  if not day or not sym:continue
  rows.append(dict(day=day,symbol=sym,kind='VCP',status='SILENT',time=v.get('recognition_time'),
     price=v.get('recognition_price') or v.get('price'),published=None,source='V_SUPPRESSED',sha256=h))
syms=sorted({r['symbol'] for r in rows})
db=sqlite3.connect(Path(a.daily_db).resolve().as_uri()+'?mode=ro',uri=True)
db.execute('PRAGMA query_only=ON');db.execute('BEGIN');db.row_factory=sqlite3.Row
bars=[]
for i in range(0,len(syms),300):
 chunk=syms[i:i+300];marks=','.join('?' for _ in chunk)
 bars.extend(dict(r) for r in db.execute('SELECT symbol,day,open,high,low,close FROM daily_ohlcv WHERE day>=? AND symbol IN ('+marks+') ORDER BY symbol,day', ['2026-08-01',*chunk]))
db.close()
sys.stdout.buffer.write(gzip.compress(json.dumps(dict(events=rows,bars=bars),ensure_ascii=False,separators=(',',':')).encode()))
