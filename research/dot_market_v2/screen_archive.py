"""Screen previously unused signal metadata. Never treats send time as receipt."""
import argparse,json
from pathlib import Path
from collections import Counter
from fractions import Fraction
from strategy_v2 import screen,dota_entry,hamilton_screen
p=argparse.ArgumentParser()
p.add_argument('--metadata',required=True);p.add_argument('--history',required=True)
p.add_argument('--index',required=True);p.add_argument('--out',required=True)
a=p.parse_args()
meta=json.loads(Path(a.metadata).read_text(encoding='utf8'))
history=json.loads(Path(a.history).read_text(encoding='utf8'))
index={r['date']:r['close'] for r in json.loads(Path(a.index).read_text(encoding='utf8'))}
rows=[]
for s in meta:
    day=s['day'];h=[r for r in history if r['symbol']==s['symbol']]
    f=screen(h,day,s.get('recognition_price'))
    prior=sorted(d for d in index if d<day)
    up=None if len(prior)<2 else index[prior[-1]]>index[prior[-2]]
    a1=dota_entry(f,s['recognition_price'],up) if f['status']=='PASS' else ('SKIP',0,f.get('reason','均線條件未通過'))
    rows.append(dict(day=day,symbol=s['symbol'],receipt='UNKNOWN',trade_allowed=False,
                     hamilton=hamilton_screen(f)['status'],dota_screen=a1[0],reason=a1[2]))
summary=dict(scope='Previously unused metadata screen only; receipt and availability UNKNOWN',
    count=len(rows),hamilton=dict(Counter(r['hamilton'] for r in rows)),
    dota=dict(Counter(r['dota_screen'] for r in rows)),rows=rows)
out=Path(a.out)
if out.exists():raise ValueError('preserve prior audit')
out.write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf8')
print(json.dumps({k:summary[k] for k in ('count','hamilton','dota')},ensure_ascii=True))
