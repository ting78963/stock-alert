from datetime import datetime,timedelta
from pathlib import Path
import tempfile
import unittest
import json

from money_flow_dot_v1 import read_candidates,capture_cohort
from money_flow_signal_archive_v1 import Archive,TPE,stamp
from money_flow_chart_v1 import init_chart,NORMALIZATION,GROUP_VERSION
from money_flow_pipeline_v1 import make_read_app

T=datetime(2020,12,17,10,0,tzinfo=TPE)
DAY="2020-12-17"
M=timedelta(minutes=1)

class CohortTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"research.db"
        self.a=Archive(self.path);self.addCleanup(self.a.close)
        init_chart(self.a.db)
        self.add_signal("b","2330","B",T-M)
        self.add_signal("v","2330","VCP",T)
        self.add_signal("b2","6166","B",T)
        self.add_signal("late","2382","B",T+M)
    def add_signal(self,eid,symbol,source,known):
        self.a.capture(event_id=eid,source=source,kind="signal",symbol=symbol,
             signal_at=T-M,received_at=known,flex={"type":"flex","altText":"synthetic","contents":{"type":"bubble"}})
    def chart(self,known,normal=NORMALIZATION,minute=T-M):
        payload={"version":GROUP_VERSION,"normalization":normal,"status":"complete",
                 "groups":{k:{"trend":{"trend_complete":True}} for k in ["large","small"]}}
        self.a.db.execute("INSERT INTO flow_group_chart VALUES(?,?,?,?)",
            ("2330",stamp(minute),stamp(known),json.dumps(payload)))
    def test_all_symbols_and_dedup(self):
        self.chart(T)
        out=read_candidates(self.path,day=DAY,cutoff=T)
        self.assertEqual(out["count"],2)
        rows={x["symbol"]:x for x in out["items"]}
        self.assertEqual(len(rows["2330"]["signals"]),2)
        self.assertTrue(rows["2330"]["flow_ready"])
        self.assertFalse(rows["6166"]["flow_ready"])
        self.assertIsNone(rows["2330"]["quote"])
    def test_future_invariance_and_frozen_cohort(self):
        before=capture_cohort(self.a,cohort_id="cycle",day=DAY,mode="offline_replay",cutoff=T)
        self.chart(T+M)
        self.assertEqual(before,capture_cohort(self.a,cohort_id="cycle",day=DAY,mode="offline_replay",cutoff=T))
        now=read_candidates(self.path,day=DAY,cutoff=T)
        self.assertEqual(before["items"],now["items"])
        with self.assertRaises(ValueError):capture_cohort(self.a,cohort_id="cycle",day=DAY,mode="offline_replay",cutoff=T+M)
    def test_old_normalization_not_ready(self):
        self.chart(T,normal=None)
        self.assertFalse(read_candidates(self.path,day=DAY,cutoff=T)["items"][0]["flow_ready"])
    def test_no_stale_minute_as_current(self):
        self.chart(T,minute=T-2*M)
        self.assertIsNone(read_candidates(self.path,day=DAY,cutoff=T)["items"][0]["flow"])
    def test_private_all_candidates_endpoint(self):
        app=make_read_app(self.path,bearer="x"*32)
        status=[]
        env={"REQUEST_METHOD":"GET","PATH_INFO":"/candidates","QUERY_STRING":"day="+DAY+"&cutoff=2020-12-17T10%3A00%3A00%2B08%3A00"}
        app(env,lambda s,h:status.append(s))
        self.assertEqual(status[-1],"401 Unauthorized")
        env["HTTP_AUTHORIZATION"]="Bearer "+"x"*32
        body=app(env,lambda s,h:status.append(s))
        self.assertEqual(status[-1],"200 OK")
        self.assertEqual(json.loads(body[0])["count"],2)

if __name__=="__main__":unittest.main()
