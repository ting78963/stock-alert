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
    def test_stage_idempotent(self):
        f=self.ledger("f.sqlite",True);h=self.ledger("h.sqlite",False)
        hb=self.p/"heartbeat.json";hb.write_text('{"at":"2026-12-28T03:00:00+00:00"}')
        self.assertEqual(stage(self.p,f,h,hb),2)
        self.assertEqual(stage(self.p,f,h,hb),0)
if __name__=="__main__":unittest.main()
