"""Offline Surface collection tests. All provider data is synthetic."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import patch

from money_flow_surface_collect_v1 import SurfaceCollector, observed_series, parse_page, session_open
from money_flow_signal_archive_v1 import TPE, stamp
from money_flow_v1 import Trend

DAY="2020-12-17"
START=datetime(2020,12,17,9,0,tzinfo=TPE)


def row(serial,at,price=100,size=10000,bid=99,ask=100):
    return {"serial":serial,"time":int(at.timestamp()*1_000_000),"price":price,
            "size":size,"bid":bid,"ask":ask}


class Pages:
    def __init__(self,pages):
        self.pages=iter(pages)
        self.calls=[]
    def fetch(self,symbol,day,offset):
        self.calls.append((symbol,day,offset))
        item=next(self.pages)
        if isinstance(item,Exception):
            raise item
        return item


class SurfaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"research.sqlite"
        self.c=SurfaceCollector(self.path)
        self.addCleanup(self.c.close)
        self.c.archive.capture(event_id="b",source="B",kind="signal",symbol="2330",
            signal_at=START,received_at=START,flex={"type":"flex","altText":"synthetic",
            "contents":{"type":"bubble"}})

    def test_session(self):
        self.assertTrue(session_open(START))
        self.assertFalse(session_open(START+timedelta(days=2)))
        self.assertFalse(session_open(START-timedelta(minutes=1)))

    def test_page_units_and_side(self):
        ts=START+timedelta(seconds=1)
        t=parse_page("2330",DAY,[row("1",ts,size=10)],ts,1000)[0]
        self.assertEqual((t.shares,t.side),(10000,"buy"))
        with self.assertRaises(ValueError):
            parse_page("2330",DAY,[row("1",ts)],START,1)

    def test_backfill_restart_and_causal_read(self):
        now=START+timedelta(minutes=2)
        p=Pages([([row("1",START+timedelta(seconds=1)),
                    row("2",START+timedelta(minutes=1,seconds=1),size=100, bid=100,ask=101)],now,1),
                 ([],now+timedelta(seconds=3),1)])
        self.assertEqual(self.c.step(now,p),"page_saved")
        early=observed_series(self.path,symbol="2330",day=DAY,cutoff=START+timedelta(minutes=1))
        self.assertEqual(early[0]["status"],"UNKNOWN")
        data=observed_series(self.path,symbol="2330",day=DAY,cutoff=now)
        self.assertEqual(data[0]["groups"]["large"]["net"],"1000000")
        self.assertEqual(data[1]["groups"]["small"]["net"],"-10000")
        self.assertEqual(data[0]["status"],"UNVERIFIED")
        self.assertFalse(data[1]["groups"]["large"]["cumulative_complete"])
        other=SurfaceCollector(self.path)
        try:
            self.assertEqual(other.step(now+timedelta(seconds=3),p),"awaiting_new_trades")
        finally:
            other.close()
        self.assertEqual(p.calls[-1][2],2)

    def test_failed_page_keeps_cursor_and_no_proof(self):
        now=START+timedelta(minutes=1)
        p=Pages([ValueError("synthetic failure")])
        self.assertEqual(self.c.step(now,p),"unknown")
        self.assertEqual(self.c.pipeline.db.execute("SELECT offset FROM surface_flow_cursor").fetchone()[0],0)
        self.assertEqual(self.c.store.db.execute("SELECT count(*) FROM minute_proofs").fetchone()[0],0)

    def test_duplicate_page_rejected(self):
        now=START+timedelta(minutes=1)
        r=row("1",START+timedelta(seconds=1))
        self.assertEqual(self.c.step(now,Pages([([r,r],now,1)])),"unknown")
        self.assertEqual(self.c.store.db.execute("SELECT count(*) FROM observations").fetchone()[0],0)

    def test_unverified_not_accepted_by_verified_engine(self):
        with self.assertRaises(ValueError):
            Trend().push(START,{"symbol":"2330","observed_at":START,"net":1,"gross":1},
                         as_of=START+timedelta(minutes=1))

    def test_budget_and_http_not_invoked_without_evidence(self):
        from money_flow_surface_collect_v1 import FuglePages
        with patch("urllib.request.urlopen") as http:
            with self.assertRaises(ValueError):
                FuglePages(Path(self.tmp.name)/"missing.json",Path(self.tmp.name)/"budget.db","fake")
            http.assert_not_called()

    def test_private_chart_route(self):
        from money_flow_pipeline_v1 import make_read_app
        app=make_read_app(self.path,bearer="x"*32)
        statuses=[]
        result=app({"REQUEST_METHOD":"GET","PATH_INFO":"/chart",
            "QUERY_STRING":"day="+DAY+"&symbol=2330","HTTP_AUTHORIZATION":"Bearer "+"x"*32},
            lambda s,h:statuses.append(s))
        self.assertEqual(statuses[-1],"200 OK")
        self.assertIn("observed_series",json.loads(result[0]))

if __name__=="__main__":
    unittest.main()
