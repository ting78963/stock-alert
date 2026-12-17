import unittest
from datetime import datetime,timedelta
from decimal import Decimal
from money_flow_signal_archive_v1 import Archive,TPE
from money_flow_v1 import ResearchStore,Trade,Coverage
from money_flow_paper_v1 import PaperLedger

class PaperTests(unittest.TestCase):
    def setUp(self):
        self.t=datetime(2026,12,17,10,0,tzinfo=TPE)
        self.m=self.t-timedelta(minutes=1)
        self.a=Archive(":memory:");self.addCleanup(self.a.close)
        self.s=ResearchStore(":memory:");self.addCleanup(self.s.close)
        self.a.capture(event_id="B:1",source="B",kind="signal",symbol="2330",signal_at=self.m,
            received_at=self.t,flex={"type":"flex","altText":"test","contents":{"type":"bubble"}})
        self.s.cover(Coverage("2330",self.m,self.t,0,0,"synthetic-authority"))
        self.p=PaperLedger(self.a,self.s,account="test",capital_cents=1000000,mode="offline_replay")
    def decide(self,**kw):
        args=dict(decision_id="a",signal_id="B:1",symbol="2330",action="BUY",shares=100,
                  reason="test only",strategy_version="v1",minutes=[self.m],as_of=self.t)
        return self.p.decide(**{**args,**kw})
    def trade(self,name,dt,price="10",shares=100,observed=None):
        self.s.save(Trade("2330",name,dt,observed or dt,Decimal(price),shares,"buy"))
    def sim(self,**kw):
        return self.p.simulate("a",**{**dict(cost_cents=10,cost_model_version="assumed-v1",as_of=self.t+timedelta(seconds=10)),**kw})
    def test_snapshot_and_duplicate(self):
        self.assertTrue(self.decide())
        self.assertFalse(self.decide())
        with self.assertRaises(ValueError):self.decide(shares=200)
    def test_no_future_signal(self):
        with self.assertRaises(ValueError):self.decide(as_of=self.t-timedelta(seconds=1))
    def test_no_incomplete_trade(self):
        with self.assertRaises(ValueError):self.decide(minutes=[self.t])
        self.assertTrue(self.decide(action="SKIP",shares=0,minutes=[self.t]))
    def test_first_trade_no_lookahead(self):
        self.decide()
        self.trade("early",self.t,price="1")
        self.trade("first",self.t+timedelta(seconds=1),price="10")
        self.trade("later",self.t+timedelta(seconds=2),price="5")
        self.trade("late-known",self.t+timedelta(seconds=1),price="3",observed=self.t+timedelta(seconds=20))
        r=self.sim()
        self.assertEqual((r["status"],r["serial"],r["price_cents"]),("SIMULATED_FILL","first",1000))
        self.assertEqual(self.p.account_state(),{"cash_cents":899990,"positions":{"2330":100}})
        self.assertEqual(self.sim(),r)
    def test_pending_and_no_backdating(self):
        self.decide()
        self.assertEqual(self.sim()["status"],"PENDING")
        with self.assertRaises(ValueError):self.decide(decision_id="b")
        with self.assertRaises(ValueError):self.decide(decision_id="b",action="SKIP",shares=0,as_of=self.t-timedelta(seconds=1))
    def test_rejected_liquidity(self):
        self.decide()
        self.trade("first",self.t+timedelta(seconds=1),shares=1)
        self.trade("later",self.t+timedelta(seconds=2))
        self.assertEqual(self.sim()["status"],"REJECTED_LIQUIDITY")
        self.assertEqual(self.p.account_state()["positions"],{})
    def test_rejected_cash(self):
        self.decide(shares=10000)
        self.trade("first",self.t+timedelta(seconds=1),shares=10000)
        self.assertEqual(self.sim()["status"],"REJECTED_CAPITAL")
    def test_no_short(self):
        self.decide(action="SELL")
        self.trade("first",self.t+timedelta(seconds=1))
        self.assertEqual(self.sim()["status"],"REJECTED_POSITION")
    def test_expired(self):
        self.decide()
        self.assertEqual(self.sim(as_of=self.t+timedelta(days=1))["status"],"EXPIRED")
    def test_realized_fifo_net_costs(self):
        self.decide()
        self.trade("buy",self.t+timedelta(seconds=1),price="10")
        self.sim()
        t=self.t+timedelta(seconds=11)
        self.decide(decision_id="sell",action="SELL",as_of=t)
        self.trade("sell",t+timedelta(seconds=1),price="11")
        self.p.simulate("sell",cost_cents=10,cost_model_version="assumed-v1",as_of=t+timedelta(seconds=2))
        self.assertEqual(self.p.performance(),{"realized_net_cents":9980,"simulated_fills":2,
                                              "open_shares":{},"unrealized_pnl":None})

    def test_mode_separation(self):
        live=PaperLedger(self.a,self.s,account="live",capital_cents=1000,mode="live_paper")
        with self.assertRaises(ValueError):live.decide(decision_id="x",signal_id="B:1",symbol="2330",action="SKIP",shares=0,reason="test",strategy_version="v1",minutes=[self.m],as_of=self.t)
        with self.assertRaises(ValueError):PaperLedger(self.a,self.s,account="test",capital_cents=1000000,mode="live_paper")

if __name__=="__main__":unittest.main()
