"""Post-run research only; never supplied to strategy decisions."""
import argparse,json,sqlite3,hashlib
from pathlib import Path
from collections import Counter
p=argparse.ArgumentParser()
p.add_argument('--run',required=True)
p.add_argument('--index',required=True,help='existing taiex_daily_v1 JSON')
a=p.parse_args()
run=Path(a.run).resolve()
db=sqlite3.connect((run/'dot-dual-offline-v1.sqlite3').as_uri()+'?mode=ro',uri=True)
db.execute('PRAGMA query_only=ON')
report=json.loads((run/'report.json').read_text(encoding='utf8'))
index=json.loads(Path(a.index).read_text(encoding='utf-8-sig'))
closes={r['date']:r['close'] for r in index['rows']}
first=closes[min(closes)] if closes else None
marks=[m for m in report['daily_marks'] if m['account']=='DOTA']
bench=[dict(day=m['day'],index_close=closes.get(m['day']),
    index_return=None if m['day'] not in closes else closes[m['day']]/first-1,
    proxy_return=None if m['equity_cents'] is None else m['equity_cents']/report['config']['capital_cents']-1,
    capital_use=None if not m['equity_cents'] else m['market_value_cents']/m['equity_cents']) for m in marks]
skips=Counter(json.loads(r[0])['reason'] for r in db.execute(
    "SELECT intent FROM paper_decisions WHERE account='DOTA' AND action='SKIP'"))
config=json.loads(db.execute("SELECT payload FROM exploration_config WHERE id='config'").fetchone()[0])
db.close()
digest=lambda b:hashlib.sha256(b).hexdigest()
result=dict(scope='post-run exploratory only',config_sha256=digest(json.dumps(config,sort_keys=True,separators=(',',':')).encode()),
    index_sha256=digest(Path(a.index).read_bytes()),benchmark=bench,skip_reasons=dict(skips),
    hypotheses=['Compare position capacity in a new run.',
                'Test the D0 proxy versus recognition-price condition in a separate period.'],
    limits=['Historical daily availability UNKNOWN','No confirmed DOTB strategy','Proxy outcomes are not verified fills'])
out=run/'experience_and_benchmark.json'
if out.exists(): raise ValueError('post-run report already exists; preserve it')
out.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
print(out)
