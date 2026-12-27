import json,sqlite3,subprocess,sys,tempfile,unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parent
class MarketSmoke(unittest.TestCase):
    def test_empty_market_preserves_capital(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            db=sqlite3.connect(p/'surface.sqlite')
            db.execute('CREATE TABLE events(event_id TEXT,source TEXT,kind TEXT,trade_day TEXT,received_at TEXT,context_json TEXT)')
            db.commit();db.close()
            (p/'daily_ohlcv.json').write_text('[]',encoding='utf8')
            subprocess.run([sys.executable,'-B',str(ROOT/'run_market.py'),'--surface-db',str(p/'surface.sqlite'),
                '--source',str(p),'--days','2026-12-22','--output',str(p/'run')],check=True,capture_output=True)
            r=json.loads((p/'run'/'report.json').read_text(encoding='utf8'))
            self.assertEqual(r['signal_count'],0)
            self.assertEqual(r['accounts']['DOTA']['final']['cash_cents'],100000000)
            self.assertEqual(r['accounts']['DOTB']['status'],'UNKNOWN_STRATEGY_NO_ORDERS')
if __name__=='__main__':unittest.main()
