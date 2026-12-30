import tempfile
import unittest
from pathlib import Path
from industry_research_v1 import IndustryJournal, breadth, research_once
from forward import calendar_2026
from engine import at, digest
from ai_research_runner_v1 import Usage

class IndustryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.days = calendar_2026("2026-12-01")["days"][:16]
        self.now = at(self.days[0], "09:10:00")
        self.clock = lambda: self.now
        self.obj = self.open("OBJECTIVE")
        self.a = self.open("A2")
        self.b = self.open("B2")
        self.obj.objective(dict(id="map", version="1", kind="MAP", source="existing:fixture",
            symbols=["2330"], primary=["semiconductor"], secondary=["foundry"], purity=None,
            available_at=self.now, expiry="2027-12-31T23:00:00+08:00"))
    def open(self, owner):
        return IndustryJournal(Path(self.tmp.name)/(owner+".sqlite"), owner, "FORWARD", self.clock)
    def tearDown(self):
        for j in (self.obj,self.a,self.b): j.close()
        self.tmp.cleanup()
    def h(self, owner):
        return dict(id="h1",owner=owner,version="1",symbol="2330",snapshot="map:1",
                    prediction=dict(low=1,high=3),invalidates="source revision",
                    counterexample="negative return",metric="return_pct",sessions=self.days,
                    strategy_version="sealed",scope="BRIEF",trigger="NEW_EVENT")
    def evidence(self):
        return dict(day=self.days[7],symbol="2330",source="fixture",version="1",
                    available_at=self.now,return_pct=2)
    def test_no_future_or_overwrite(self):
        self.a.register(self.h("A2"),self.obj)
        with self.assertRaises(ValueError): self.a.register(dict(self.h("A2"),prediction=dict(low=5,high=6)),self.obj)
        with self.assertRaises(ValueError): self.a.score("h1",7,self.evidence(),"unknown")
        with self.assertRaises(ValueError): self.b.get("hypothesis","h1",self.now)
    def test_maturity_and_immutable_score(self):
        self.a.register(self.h("A2"),self.obj)
        self.now=at(self.days[7],"13:31:00")
        result=self.a.score("h1",7,self.evidence(),"consistent")
        self.assertTrue(result)
        with self.assertRaises(ValueError): self.a.score("h1",7,dict(self.evidence(),return_pct=-2),"error")
    def test_snapshot_and_account_isolation(self):
        with self.assertRaises(ValueError): self.b.register(self.h("A2"),self.obj)
        self.a.baseline("d","signal",dict(signal_id="signal",symbol="2330",action="BUY"),self.now)
        with self.assertRaises(ValueError): self.a.enriched("d","map:1",dict(signal_id="other",symbol="2330"),self.obj,self.now,lambda *_:True)
        self.b.baseline("d","signal",dict(signal_id="signal",symbol="2330",action="BUY"),self.now)
        with self.assertRaises(ValueError): self.b.enriched("d","map:1",dict(signal_id="signal",symbol="2330",action="SKIP"),self.obj,self.now,lambda *_:True)
        with self.assertRaises(ValueError): self.a.enriched("d","map:1",dict(signal_id="signal",symbol="2330",action="SKIP"),self.obj,self.now,lambda *_:False)
    def test_event_dedup_and_no_repeat_on_failure(self):
        calls=[]
        def fail(*args,**kwargs):
            calls.append(1)
            raise ValueError("interrupted")
        for _ in range(2):
            with self.assertRaises(ValueError):
                research_once(self.a,self.obj,"map:1","NEW_EVENT","v1","unused",reserve_tokens=100,runner=fail)
        self.assertEqual(len(calls),1)
    def test_future_and_coverage(self):
        event=dict(id="e",available_at=self.now,member=None)
        rows=[dict(symbol="2330",available_at=self.now,member=True,above20=True,turnover=10)]
        result=breadth([event,event],rows,asof=self.now,coverage="observed subset")
        self.assertEqual(result["all_events"],1)
        self.assertEqual(result["unknown_events"],1)
        with self.assertRaises(ValueError): breadth([dict(event,available_at="2027-01-01T00:00:00+08:00")],rows,asof=self.now,coverage=None)
    def test_industry_budget(self):
        u=Usage(Path(self.tmp.name)/"usage.sqlite")
        try:
            u.reserve("one","industry",60000,clock=self.clock)
            with self.assertRaises(ValueError): u.reserve("two","industry",8001,clock=self.clock)
            u.reserve("trade","intraday",100000,clock=self.clock)
            u.settle("one",1000,dict(source="fixture"))
            u.reserve("three","industry",67000,clock=self.clock)
        finally: u.close()

if __name__ == "__main__": unittest.main()
