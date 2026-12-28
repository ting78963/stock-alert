import json,sqlite3,tempfile,unittest
from pathlib import Path
from dashboard_v1 import snapshot,wrap
from surface_dashboard_sync_v1 import stage
from engine import canon,ACCOUNTS

class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name)
    def tearDown(self):self.tmp.cleanup()
    def ledger(self,name,forward):
        p=self.p/name;c=sqlite3.connect(p)
        c.executescript("""
        CREATE TABLE dot_config(id,payload);
        CREATE TABLE paper_accounts(account,capital_cents);
        CREATE TABLE paper_decisions(account,id,at,symbol,action,shares,intent,evidence);
        CREATE TABLE paper_results(account,id,at,status,detail);
        CREATE TABLE dot_marks(account,day,payload);
        CREATE TABLE dot_versions(account,version,at,payload);
        CREATE TABLE dot_discussion(seq INTEGER PRIMARY KEY,account,at,author,payload);
        CREATE TABLE dot_journal(seq INTEGER PRIMARY KEY,account,at,kind,payload);
        """)
        c.execute("INSERT INTO dot_config VALUES (?,?)",("timeline",canon({"type":"FORWARD" if forward else "HISTORICAL"})))
        for a in ACCOUNTS:c.execute("INSERT INTO paper_accounts VALUES (?,?)",(a,100000000))
        c.execute("INSERT INTO paper_decisions VALUES (?,?,?,?,?,?,?,?)",
          ("A1","d","2026-12-28T02:00:00+00:00","2330","BUY",0,canon({"reason":"test"}),canon({"signal_id":"s"})))
        c.execute("INSERT INTO paper_results VALUES (?,?,?,?,?)",
          ("A1","d","2026-12-28T02:00:00+00:00","UNKNOWN_OR_UNFILLED","{}"))
        c.commit();c.close();return p
    def test_missing_is_not_trade_or_profit(self):
        p=self.ledger("f.sqlite",True);d=snapshot(p,"forward")
        self.assertEqual(len(d["accounts"]),4)
        self.assertEqual(len(d["candidates"]),1)
        self.assertEqual(len(d["unknowns"]),1)
        self.assertEqual(d["trades"],[])
        self.assertIsNone(d["accounts"]["A1"]["equity_cents"])
        self.assertEqual(wrap(d)["scope"],"BRIEF")
        with self.assertRaises(ValueError):snapshot(p,"history")
    def test_intraday_fill_has_no_invented_mark(self):
        p=self.ledger("f.sqlite",True);c=sqlite3.connect(p)
        c.execute("INSERT INTO paper_decisions VALUES (?,?,?,?,?,?,?,?)",
          ("A1","buy","2026-12-28T03:00:00+00:00","2330","BUY",10,"{}","{}"))
        c.execute("INSERT INTO paper_results VALUES (?,?,?,?,?)",
          ("A1","buy","2026-12-28T03:01:00+00:00","SIMULATED_FILL",
           canon(dict(shares=10,share_delta=10,cash_delta_cents=-100100,price_cents=10000,cost_cents=100))))
        c.commit();c.close();d=snapshot(p,"forward")
        self.assertEqual(d["accounts"]["A1"]["cash_cents"],99899900)
        self.assertIsNone(d["accounts"]["A1"]["equity_cents"])
        self.assertIsNone(d["market_time"])
        self.assertEqual(d["positions"][0]["shares"],10)
        self.assertIsNone(d["positions"][0]["price_cents"])
    def test_stage_idempotent(self):
        f=self.ledger("f.sqlite",True);h=self.ledger("h.sqlite",False)
        hb=self.p/"heartbeat.json";hb.write_text('{"at":"2026-12-28T03:00:00+00:00"}')
        self.assertEqual(stage(self.p,f,h,hb),2)
        self.assertEqual(stage(self.p,f,h,hb),0)
if __name__=="__main__":unittest.main()
