"""Offline integration tests; all market data and timestamps are synthetic."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from money_flow_signal_archive_v1 import Archive
from money_flow_pipeline_v1 import Pipeline, ingest_batch, read_view, make_read_app
from money_flow_v1 import ResearchStore, Trade, Coverage
from money_flow_delivery_import_v1 import import_receipt
from money_flow_delivery_receipt_v1 import make_receipt
from line_signal_notifier_v3 import build_flex
from a_vcp_flex_v1 import build_vcp_flex
from f15_eod_signal_report import flex_messages
from vcp_eod_watchlist_v1 import build_flex as vcp_eod_flex

DAY="2026-12-17"
T="2026-12-17T10:00:00+08:00"


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"research.db"
        self.archive=Archive(self.path)
        self.addCleanup(self.archive.close)
        self.pipe=Pipeline(self.path)
        self.addCleanup(self.pipe.close)
        self.store=ResearchStore(self.path)
        self.addCleanup(self.store.close)

    def event(self,source="B",kind="signal",symbol="2330",eid="b"):
        flex=build_flex({"signal_class":"A","stock_id":symbol,"stock_name":"台積電",
                         "recognition_time":"10:00","recognition_source":"FLOW"})
        return self.archive.capture(event_id=eid,source=source,kind=kind,symbol=symbol,
             signal_at=T,received_at=T,flex=flex,trade_day=DAY)

    def test_arrival_orders_and_replay(self):
        for first,second in (("B","VCP"),("VCP","B")):
            symbol="2330" if first=="B" else "6166"
            self.event(first,symbol=symbol,eid=first+symbol)
            self.event(second,symbol=symbol,eid=second+symbol)
            self.assertEqual(self.event(second,symbol=symbol,eid=second+symbol),(False,False))
        self.pipe.enqueue(self.archive);self.pipe.enqueue(self.archive)
        self.assertEqual(len(read_view(self.path,"jobs",DAY)),2)
        self.assertEqual(len(read_view(self.path,"signals",DAY)),4)

    def test_claim_restart_and_unknown(self):
        self.event();self.pipe.enqueue(self.archive)
        self.assertIsNotNone(self.pipe.claim(T,"worker1",60))
        self.assertIsNone(self.pipe.claim(T,"worker2",60))
        later="2026-12-17T10:02:00+08:00"
        self.assertIsNone(self.pipe.claim(later,"worker2",60))
        self.assertEqual(read_view(self.path,"jobs",DAY)[0]["state"],"unknown")
        with self.assertRaises(ValueError): self.pipe.resolve_unknown(DAY,"2330")
        self.pipe.resolve_unknown(DAY,"2330",verified_no_request=True)
        self.assertIsNotNone(self.pipe.claim(later,"worker2",60))
        with self.assertRaises(ValueError): self.pipe.checkpoint(DAY,"2330","worker1",later,{})

    def test_fifo_replay_and_asof(self):
        self.event();self.pipe.enqueue(self.archive);self.pipe.claim(T,"w",60)
        t=datetime.fromisoformat(T)
        trade=Trade("2330","1",t-timedelta(seconds=30),t,Decimal("100"),1000,"buy")
        self.assertEqual(ingest_batch(self.pipe,self.store,day=DAY,symbol="2330",
            owner="w",now=T,offset=0,trades=[trade]),1)
        self.pipe.claim(T,"w",60)
        with self.assertRaises(ValueError):
            ingest_batch(self.pipe,self.store,day=DAY,symbol="2330",owner="w",now=T,offset=0,trades=[])
        self.assertEqual(ingest_batch(self.pipe,self.store,day=DAY,symbol="2330",
            owner="w",now=T,offset=1,trades=[],done=True),1)
        self.assertEqual(read_view(self.path,"jobs",DAY)[0]["state"],"done")

    def test_minute_asof_and_missing(self):
        self.event();self.pipe.enqueue(self.archive);self.pipe.claim(T,"w",60)
        t=datetime.fromisoformat(T)
        minute=t-timedelta(minutes=1)
        proof=Coverage("2330",minute,t,0,0,"synthetic-independent")
        ingest_batch(self.pipe,self.store,day=DAY,symbol="2330",owner="w",now=T,
                     offset=0,trades=[],proofs=[proof],done=True)
        row=self.pipe.db.execute("SELECT payload FROM flow_trends").fetchone()
        result=json.loads(row[0])
        self.assertEqual(result["state"],"warming")
        self.assertIsNone(result["intensity"])
        self.assertFalse(result["trend_complete"])

    def test_eod_does_not_enqueue(self):
        self.event("F15","eod",None,"eod")
        self.pipe.enqueue(self.archive)
        self.assertEqual(read_view(self.path,"jobs",DAY),[])

    def test_private_read_only_app(self):
        self.event()
        app=make_read_app(self.path,bearer="x"*32)
        statuses=[]
        env={"REQUEST_METHOD":"GET","PATH_INFO":"/signals","QUERY_STRING":"day="+DAY}
        app(env,lambda s,h:statuses.append(s))
        self.assertEqual(statuses[-1],"401 Unauthorized")
        body=app({**env,"HTTP_AUTHORIZATION":"Bearer "+"x"*32},lambda s,h:statuses.append(s))
        self.assertEqual(statuses[-1],"200 OK")
        self.assertEqual(json.loads(body[0])["items"][0]["event_id"],"b")
        app({**env,"HTTP_AUTHORIZATION":"Bearer "+"x"*32,"REQUEST_METHOD":"POST"},lambda s,h:statuses.append(s))
        self.assertEqual(statuses[-1],"405 Method Not Allowed")

    def test_strong_display_original_only_and_point_in_time(self):
        from money_flow_pipeline_v1 import _signal_display
        context={"stock_name":"台積電","line_quality_assessment_v1":{
            "schema":"line_quality_v1","status":"EVALUATED","core":True,
            "six_advantage":True,"hint":"six_advantage"},
            "line_indicator_snapshot_v1":{"strong_buy":True,"strong_technical":True,
                "strong_liquidity":{"version":"strong_liquidity_v1","status":"PASS","observed_at":T}}}
        flex={"type":"flex","altText":"測試","contents":{"type":"bubble","body":{
            "type":"box","layout":"vertical","contents":[{"type":"text","text":"🔥 強勢辨識訊號 🔥"}]}}}
        published="2026-12-17T10:00:05+08:00"
        received="2026-12-17T10:01:00+08:00"
        self.archive.capture(event_id="strong",source="B",kind="signal",
            symbol="2330",signal_at=T,published_at=published,received_at=received,
            flex=flex,context=context)
        self.assertEqual(read_view(self.path,"signals",DAY,cutoff=published),[])
        row=read_view(self.path,"signals",DAY,cutoff=received)[0]
        self.assertEqual(row["quality"],"six_advantage")
        self.assertEqual(row["strong_signal"]["source"],"original_flex")
        self.assertEqual(row["strong_signal"]["available_at"],row["received_at"])
        self.assertEqual(row["strong_signal"]["confirmed_at"],row["published_at"])
        context["line_indicator_snapshot_v1"]["strong_liquidity"]["observed_at"]="2026-12-17T10:02:00+08:00"
        self.archive.capture(event_id="future",source="B",kind="signal",
            symbol="6166",signal_at=T,published_at=published,received_at=received,
            flex=flex,context=context)
        self.assertIsNone(read_view(self.path,"signals",DAY,"6166",cutoff=received)[0]["strong_signal"])
        self.event(symbol="2317",eid="ordinary")
        self.assertIsNone(read_view(self.path,"signals",DAY,"2317",cutoff=received)[0]["strong_signal"])

    def test_actual_vcp_flex_receipt(self):
        event={"stock_id":"6166","name":"凌華","pivot":98.4,"price":99.5,
               "date":DAY,"recognition_time":"10:00"}
        flex=build_vcp_flex(event)
        receipt=make_receipt(source="VCP",kind="signal",day=DAY,retry=str(uuid.uuid4()),
                             messages=[flex],event=event)
        self.assertEqual(import_receipt(self.archive,receipt),[(True,True)])
        saved=read_view(self.path,"signals",DAY,"6166")[0]
        self.assertEqual(json.loads(saved["flex_json"]),flex)

    def test_actual_eod_flex_archived(self):
        report={"date":DAY,"rows":[],"total":0,"counts":dict.fromkeys(("P1","A","B","C","VCP"),0),"unique_stocks_by_class":dict.fromkeys(("P1","A","B","C","VCP"),0),
                "unique_stock_count":0,"trajectory_total":0,"delayed":0,"limit_up_like":0}
        messages=flex_messages(report)
        self.assertTrue(messages)
        receipt=make_receipt(source="F15",kind="eod",day=DAY,retry=str(uuid.uuid4()),messages=messages)
        result=import_receipt(self.archive,receipt)
        self.assertEqual(len(result),len(messages))
        self.pipe.enqueue(self.archive)
        self.assertEqual(read_view(self.path,"jobs",DAY),[])

    def test_actual_vcp_eod_flex(self):
        messages=vcp_eod_flex({"day":DAY,"near":[],"first_breakout":[],"evaluated":0,"missing_metadata":0,"missing_history":0})
        receipt=make_receipt(source="VCP",kind="eod",day=DAY,retry=str(uuid.uuid4()),messages=messages)
        self.assertEqual(len(import_receipt(self.archive,receipt)),len(messages))
        self.pipe.enqueue(self.archive)
        self.assertEqual(read_view(self.path,"jobs",DAY),[])


if __name__=="__main__":
    unittest.main()

