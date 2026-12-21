import unittest
from money_flow_dual_fill_v1 import simulate_fill

class FillTests(unittest.TestCase):
    def setUp(self):
        self.d=dict(action="BUY",symbol="2330",shares=1000,at="2026-12-22T09:10:00+08:00")
        self.o=dict(symbol="2330",traded_at="2026-12-22T09:10:01+08:00",
            available_at="2026-12-22T09:10:02+08:00",source_evidence="fixture",
            price_cents=10000,executable_shares=1000,limit_locked=False,side="ASK")
        self.s=dict(cash_cents=100000000,positions={})
        self.p=dict(version="fixture",buy_bps=10,sell_bps=40,minimum_cents=0)
    def run_fill(self, rows=None):
        return simulate_fill(self.d,[self.o] if rows is None else rows,self.s,
            as_of="2026-12-22T09:11:00+08:00",cost_policy=self.p)
    def test_arithmetic(self):
        r=self.run_fill()
        self.assertEqual(r["status"],"SIMULATED_FILL")
        self.assertEqual(r["cash_delta_cents"],-10010000)
    def test_no_liquidity(self):
        self.o["limit_locked"]=True
        self.assertEqual(self.run_fill()["status"],"UNKNOWN_OR_UNFILLED")
    def test_capital(self):
        self.s["cash_cents"]=1
        self.assertEqual(self.run_fill()["status"],"REJECTED_CAPITAL")
    def test_position(self):
        self.d["action"]="SELL"
        self.o["side"]="BID"
        self.assertEqual(self.run_fill()["status"],"REJECTED_POSITION")
    def test_future_append(self):
        later={**self.o,"available_at":"2026-12-22T09:12:00+08:00","price_cents":99999}
        self.assertEqual(self.run_fill(),self.run_fill([later,self.o]))
