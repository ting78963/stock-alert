import unittest
from money_flow_dual_execution_v1 import execution_candidate

class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.d = dict(action="BUY",symbol="2330",shares=1000,at="2026-12-22T09:10:00+08:00")
        self.o = dict(symbol="2330",traded_at="2026-12-22T09:10:01+08:00",
            available_at="2026-12-22T09:10:02+08:00",source_evidence="fixture",
            price_cents=100000,executable_shares=1000,limit_locked=False,side="ASK")
    def check(self, **changes):
        return execution_candidate(decision=self.d,observation={**self.o,**changes},
            as_of="2026-12-22T09:11:00+08:00")
    def test_candidate_not_fill(self):
        self.assertEqual(self.check(),"CANDIDATE_ONLY")
    def test_locked(self):
        self.assertEqual(self.check(limit_locked=True),"LIMIT_LOCK")
    def test_unknown(self):
        self.assertEqual(self.check(limit_locked=None),"UNKNOWN")
    def test_late(self):
        self.assertEqual(self.check(available_at="2026-12-22T09:12:00+08:00"),"OUTSIDE_WINDOW")
    def test_same_time(self):
        self.assertEqual(self.check(traded_at=self.d["at"]),"OUTSIDE_WINDOW")
    def test_liquidity(self):
        self.assertEqual(self.check(executable_shares=999),"INSUFFICIENT_LIQUIDITY")
    def test_side(self):
        self.assertEqual(self.check(side="BID"),"WRONG_SIDE")
