import tempfile
import unittest
from money_flow_dual_accounts_v1 import DualAccounts
from money_flow_dual_replay_v1 import build_commitment
from money_flow_dual_transaction_v1 import execute_proxy

H = "a" * 64
CAP = 100000000

def fixture(day, action="BUY", ident="buy"):
    at = day+"T09:10:00+08:00"
    seal = build_commitment(trade_day=day, locked_at=day+"T08:40:00+08:00",
        engine_sha256=H, seed=42, common_rules={"cost_policy":dict(version="fixture",buy_bps=10,sell_bps=40,minimum_cents=0)},
        accounts={k:{"strategy":{"fixture":True},"knowledge":[]} for k in ("DOTA","DOTB")}, prior_manifest=[])
    return dict(account="DOTA",seal=seal,engine_sha256=H,expected_sha256=seal["sha256"],
        decision=dict(id=ident,action=action,symbol="2330",shares=1000,at=at,entry_refs=["e"]),
        evidence_rows=[dict(id="e",kind="tick",symbol="2330",event_time=day+"T09:00:00+08:00",
            available_at=day+"T09:01:00+08:00",source_evidence="fixture",payload={"price":100})],
        observations=[dict(symbol="2330",traded_at=day+"T09:10:01+08:00",available_at=day+"T09:10:02+08:00",
            source_evidence="fixture",price_cents=10000 if action=="BUY" else 10500,
            executable_shares=1000,limit_locked=False,side="ASK" if action=="BUY" else "BID")],
        as_of=day+"T09:11:00+08:00")

class TransactionTests(unittest.TestCase):
    def test_buy_restart_sell(self):
        with tempfile.TemporaryDirectory() as root:
            a=DualAccounts(capital_cents=CAP,research_dir=root)
            try:
                r=execute_proxy(a,**fixture("2026-12-22"))
                self.assertEqual(r["status"],"SIMULATED_FILL")
                self.assertEqual(a.state("DOTA")["cash_cents"],CAP-10010000)
                self.assertEqual(a.state("DOTB"),{"cash_cents":CAP,"positions":{}})
            finally:
                a.close()
            b=DualAccounts(capital_cents=CAP,research_dir=root)
            try:
                r=execute_proxy(b,**fixture("2026-12-23","SELL","sell"))
                self.assertEqual(r["status"],"SIMULATED_FILL")
                self.assertEqual(b.state("DOTA")["cash_cents"],CAP-10010000+10458000)
                self.assertEqual(b.state("DOTB"),{"cash_cents":CAP,"positions":{}})
            finally:
                b.close()

    def test_duplicate_and_conflict(self):
        a=DualAccounts(capital_cents=CAP)
        self.addCleanup(a.close)
        f=fixture("2026-12-22")
        r=execute_proxy(a,**f)
        state=a.state("DOTA")
        self.assertEqual(execute_proxy(a,**f),r)
        self.assertEqual(a.state("DOTA"),state)
        f["decision"]["shares"]=500
        with self.assertRaises(ValueError):
            execute_proxy(a,**f)
        self.assertEqual(a.state("DOTA"),state)

    def test_future_evidence_rejected(self):
        a=DualAccounts(capital_cents=CAP)
        self.addCleanup(a.close)
        f=fixture("2026-12-22")
        f["evidence_rows"][0]["available_at"]=f["decision"]["at"]
        with self.assertRaises(ValueError):
            execute_proxy(a,**f)
        self.assertEqual(a.state("DOTA"),{"cash_cents":CAP,"positions":{}})

    def test_rollback_on_result_insert_failure(self):
        a=DualAccounts(capital_cents=CAP)
        self.addCleanup(a.close)
        a._db.execute("CREATE TEMP TRIGGER fail_result BEFORE INSERT ON paper_results BEGIN SELECT RAISE(ABORT, 'fixture failure'); END")
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            execute_proxy(a,**fixture("2026-12-22"))
        self.assertEqual(a._db.execute("SELECT count(*) FROM paper_decisions").fetchone()[0],0)
        self.assertEqual(a.state("DOTA"),{"cash_cents":CAP,"positions":{}})
        a._db.execute("DROP TRIGGER fail_result")
        self.assertEqual(execute_proxy(a,**fixture("2026-12-22"))["status"],"SIMULATED_FILL")
