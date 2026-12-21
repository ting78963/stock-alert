"""Accounting regression only: synthetic fills, not execution evidence."""
import tempfile
import unittest
from money_flow_dual_accounts_v1 import DualAccounts
from money_flow_signal_archive_v1 import canonical

class LifecycleTests(unittest.TestCase):
    def test_cross_session_fifo_and_restart(self):
        with tempfile.TemporaryDirectory() as root:
            a = DualAccounts(capital_cents=100000000,research_dir=root)
            def fixture(account, ident, at, action, price, cost):
                shares=1000
                sign=1 if action=="BUY" else -1
                detail=dict(symbol="2330",shares=shares,price_cents=price,
                    cost_cents=cost,cash_delta_cents=-sign*price*shares-cost,
                    share_delta=sign*shares)
                with a._db:
                    a._db.execute("INSERT INTO paper_decisions VALUES (?,?,?,?,?,?,?,?)",
                        (account,ident,at,"2330",action,shares,"fixture","fixture"))
                    a._db.execute("INSERT INTO paper_results VALUES (?,?,?,?,?)",
                        (account,ident,at,"SIMULATED_FILL",canonical(detail)))
            fixture("DOTA","buy","2026-12-22T01:10:00+00:00","BUY",10000,1000)
            self.assertEqual(a.state("DOTA"),dict(cash_cents=89999000,positions={"2330":1000}))
            a.close()
            a=DualAccounts(capital_cents=100000000,research_dir=root)
            try:
                self.assertEqual(a.state("DOTA")["positions"],{"2330":1000})
                fixture("DOTA","sell","2026-12-23T01:10:00+00:00","SELL",10500,2000)
                self.assertEqual(a.state("DOTA"),dict(cash_cents=100497000,positions={}))
                self.assertEqual(a.performance("DOTA")["realized_net_cents"],497000)
                self.assertEqual(a.state("DOTB"),dict(cash_cents=100000000,positions={}))
            finally:
                a.close()
