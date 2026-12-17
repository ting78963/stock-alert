import json
from datetime import datetime,timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from money_flow_signal_archive_v1 import Archive,TPE,stamp
from money_flow_v1 import ResearchStore,Trade,Coverage
from money_flow_chart_v1 import init_chart,NORMALIZATION,GROUP_VERSION
from money_flow_dot_v1 import capture_cohort
from money_flow_dot_round_v1 import record_round,capture_benchmark
from money_flow_paper_v1 import PaperLedger

T=datetime(2020,12,17,10,0,tzinfo=TPE)
DAY="2020-12-17"
M=timedelta(minutes=1)

class RoundTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        path=Path(self.tmp.name)/"r.db"
        self.a=Archive(path);self.addCleanup(self.a.close)
        self.s=ResearchStore(path);self.addCleanup(self.s.close)
        self.p=PaperLedger(self.a,self.s,account="test",mode="offline_replay",capital_cents=1000000)
        init_chart(self.a.db)
        for symbol in ("2330","6166"):
            self.a.capture(event_id=symbol,source="B",kind="signal",symbol=symbol,signal_at=T-M,
               received_at=T,flex={"type":"flex","altText":"test","contents":{"type":"bubble"}})
        payload={"version":GROUP_VERSION,"normalization":NORMALIZATION,"status":"complete",
                 "groups":{k:{"trend":{"trend_complete":True}} for k in ["large","small"]}}
        self.a.db.execute("INSERT INTO flow_group_chart VALUES(?,?,?,?)",
            ("2330",stamp(T-M),stamp(T),json.dumps(payload)))
        self.s.cover(Coverage("2330",T-M,T,0,0,"synthetic"))
        capture_cohort(self.a,cohort_id="c",day=DAY,mode="offline_replay",cutoff=T)
        self.choices=[dict(symbol="2330",signal_id="2330",action="BUY",shares=100,reason="synthetic"),
                      dict(symbol="6166",signal_id="6166",action="SKIP",shares=0,reason="unknown")]
    def round(self,**kw):
        return record_round(self.a,**{**dict(round_id="r",cohort_id="c",account="test",
                     strategy_version="test-v1",choices=self.choices,as_of=T),**kw})
    def decide(self,**kw):
        return self.p.decide(**{**dict(decision_id="p",round_id="r",signal_id="2330",symbol="2330",
                    action="BUY",shares=100,reason="synthetic",strategy_version="test-v1",
                    minutes=[T-M],as_of=T+timedelta(seconds=2)),**kw})
    def fill_minute(self,symbol,minute,price):
        self.s.save(Trade(symbol,stamp(minute),minute+timedelta(seconds=10),minute+M,
                          Decimal(price),100,"buy"))
        self.s.cover(Coverage(symbol,minute,minute+M,1,100,"synthetic"))
    def test_requires_all_and_immutable(self):
        with self.assertRaises(ValueError):self.round(choices=self.choices[:1])
        self.assertTrue(self.round())
        self.assertFalse(self.round())
        c=[dict(x) for x in self.choices];c[0]["shares"]=200
        with self.assertRaises(ValueError):self.round(choices=c)
    def test_unknown_cannot_buy(self):
        c=[dict(x) for x in self.choices];c[1].update(action="BUY",shares=100)
        with self.assertRaises(ValueError):self.round(choices=c)
    def test_round_bound_and_frozen_cutoff(self):
        self.round()
        with self.assertRaises(ValueError):self.decide(shares=200)
        self.assertTrue(self.decide())
        ev=json.loads(self.a.db.execute("SELECT evidence FROM paper_decisions").fetchone()[0])
        self.assertEqual(ev["cutoff"],stamp(T))
        self.assertEqual(self.a.db.execute("SELECT COUNT(*) FROM dot_paper_links").fetchone()[0],1)
        self.assertFalse(self.decide())
    def test_round_does_not_advance_evidence(self):
        self.round()
        with self.assertRaises(ValueError):self.decide(minutes=[T],as_of=T+2*M)
    def test_benchmark_compares_selected_skipped_and_missing(self):
        self.round()
        start,end=T+M,T+6*M
        for sym,p1,p2 in (("2330","100","102"),("6166","100","101")):
            self.fill_minute(sym,start,p1)
            self.fill_minute(sym,end,p2)
        early=capture_benchmark(self.a,self.s,round_id="r",horizon_minutes=5,cutoff=end)
        self.assertTrue(all(x["status"]=="PENDING" for x in early["items"]))
        later=capture_benchmark(self.a,self.s,round_id="r",horizon_minutes=5,cutoff=end+M)
        self.assertEqual({x["action"]:Decimal(x["price_return"]) for x in later["items"]},
                         {"BUY":Decimal(".02"),"SKIP":Decimal(".01")})
        self.assertEqual(early,capture_benchmark(self.a,self.s,round_id="r",horizon_minutes=5,cutoff=end))
    def test_unknown_outcome_not_zero(self):
        self.round()
        self.fill_minute("2330",T+M,"100")
        result=capture_benchmark(self.a,self.s,round_id="r",horizon_minutes=5,cutoff=T+7*M)
        self.assertEqual({x["status"] for x in result["items"]},{"UNKNOWN"})
        self.assertTrue(all(x["price_return"] is None for x in result["items"]))

if __name__=="__main__":unittest.main()
