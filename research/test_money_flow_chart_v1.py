"""Synthetic causal chart tests; no Fugle calls."""
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from money_flow_chart_v1 import read_chart, record_quote, group_amounts, GROUPS
from money_flow_pipeline_v1 import Pipeline, ingest_batch, make_read_app
from money_flow_signal_archive_v1 import Archive, TPE
from money_flow_v1 import ResearchStore, Trade, Coverage, CUTS

D=Decimal
START=datetime(2020,12,17,9,0,tzinfo=TPE)
DAY="2020-12-17"
M=timedelta(minutes=1)


class ChartTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"research.db"
        self.a=Archive(self.path);self.addCleanup(self.a.close)
        self.p=Pipeline(self.path);self.addCleanup(self.p.close)
        self.s=ResearchStore(self.path);self.addCleanup(self.s.close)
        self.a.capture(event_id="b",source="B",kind="signal",symbol="2330",
            signal_at=START,received_at=START,flex={"type":"flex","altText":"synthetic",
            "contents":{"type":"bubble"}})
        self.p.enqueue(self.a)
        self.p.claim(START+M,"worker",3600)

    def fill(self):
        now=START+10*M+timedelta(seconds=10)
        trades=[];proofs=[]
        for i in range(10):
            m=START+i*M
            trades.extend([Trade("2330","L"+str(i),m+timedelta(seconds=1),m+M,
                                 D("100"),10000,"buy"),
                           Trade("2330","S"+str(i),m+timedelta(seconds=2),m+M,
                                 D("100"),100,"sell")])
            proofs.append(Coverage("2330",m,m+M,2,10100,"synthetic-independent"))
        record_quote(self.p.db,symbol="2330",market_at=START+9*M+timedelta(seconds=30),
            observed_at=now,price="100.5",raw_bid=120,raw_ask=230,
            unit="synthetic-units",source="Fugle quote fixture")
        ingest_batch(self.p,self.s,day=DAY,symbol="2330",owner="worker",now=now,
                     offset=0,trades=trades,proofs=proofs,done=True)
        return now

    def test_independent_opposite_flow(self):
        now=self.fill()
        chart=read_chart(self.path,symbol="2330",day=DAY,cutoff=now)
        self.assertEqual(len(chart["items"]),10)
        last=chart["items"][-1]
        large,small=last["groups"]["large"],last["groups"]["small"]
        self.assertEqual(D(large["net"]),D("1000000"))
        self.assertEqual(D(small["net"]),D("-10000"))
        self.assertEqual(D(large["cumulative_net"]),D("10000000"))
        self.assertEqual(D(small["cumulative_net"]),D("-100000"))
        self.assertEqual(large["trend"]["state"],"persistent")
        self.assertEqual(small["trend"]["state"],"persistent")
        self.assertGreater(D(large["trend"]["interval_net"]),0)
        self.assertLess(D(small["trend"]["interval_net"]),0)
        self.assertEqual(D(large["trend"]["intensity"]),D("1000000")/D("1010000"))
        self.assertEqual(D(small["trend"]["intensity"]),-D("10000")/D("1010000"))
        self.assertEqual(last["price"],"100.5")
        self.assertEqual(last["raw_fugle"]["tradeVolumeAtBid"],"120")

    def test_late_data_not_backdated(self):
        self.fill()
        early=read_chart(self.path,symbol="2330",day=DAY,cutoff=START+5*M)
        self.assertEqual(len(early["items"]),5)
        self.assertTrue(all(x["status"]=="UNKNOWN" for x in early["items"]))
        self.assertTrue(all(x["groups"]["large"]["net"] is None for x in early["items"]))

    def test_bucket_boundaries_and_missing(self):
        from bisect import bisect_right
        self.assertIn(bisect_right(CUTS,D("99999")),GROUPS["small"])
        self.assertNotIn(bisect_right(CUTS,D("100000")),GROUPS["small"])
        self.assertIn(bisect_right(CUTS,D("1000000")),GROUPS["large"])
        self.assertNotIn(bisect_right(CUTS,D("999999")),GROUPS["large"])
        self.assertIsNone(group_amounts({"status":"missing","bins":{}},GROUPS["large"])["net"])
        self.assertEqual(group_amounts({"status":"complete","bins":{}},GROUPS["small"])["net"],"0")

    def test_quote_not_inferred_or_future(self):
        now=self.fill()
        with self.assertRaises(ValueError):
            record_quote(self.p.db,symbol="2330",market_at=now+M,observed_at=now,
                         price=100,raw_bid=0,raw_ask=0,unit="shares",source="fixture")
        chart=read_chart(self.path,symbol="2330",day=DAY,cutoff=now)
        self.assertIsNone(chart["items"][0]["raw_fugle"])

    def test_private_endpoint(self):
        now=self.fill()
        app=make_read_app(self.path,bearer="x"*32);status=[]
        env={"REQUEST_METHOD":"GET","PATH_INFO":"/chart",
             "QUERY_STRING":"day="+DAY+"&symbol=2330","HTTP_AUTHORIZATION":"Bearer "+"x"*32}
        import json
        body=app(env,lambda s,h:status.append(s))
        self.assertEqual(status[-1],"200 OK")
        self.assertEqual(json.loads(body[0])["version"],"candidate-amount-v1")


if __name__=="__main__":
    unittest.main()
