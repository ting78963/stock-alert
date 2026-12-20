from contextlib import closing
from pathlib import Path
import json
import tempfile
import unittest
import uuid

from money_flow_handoff_v1 import Outbox, receive
from money_flow_publisher_once_v1 import stage_day, publish_pending
from money_flow_signal_archive_v1 import Archive

DAY = "2026-12-17"
def event(symbol="2330"):
    return {"schema":"b_signal_event_v2","date":DAY,"stock_id":symbol,
            "signal_class":"P1","recognition_time":"09:30","live_known_time":"09:31",
            "line_sent":True,"flex_v3_sent":True,
            "flex_v3_sent_at_utc":DAY+"T01:32:00+00:00",
            "line_retry_key":str(uuid.uuid5(uuid.NAMESPACE_URL,
                "b-signal:"+DAY+"|"+symbol+"|P1|09:30")),
            "line_flex_v3_snapshot":{"type":"flex","altText":"原始","contents":{"type":"bubble"}},
            "outcome_post_t0":{"gain":99}}

class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.day=self.root/"b_live_runner_v2_p1"/DAY
        self.day.mkdir(parents=True)
        self.out=Outbox(self.root/"out.sqlite")
    def tearDown(self):
        self.out.close()
        self.tmp.cleanup()
    def write(self, record, symbol="2330", name="p1_signal_event.json"):
        folder=self.day/symbol
        folder.mkdir(exist_ok=True)
        path=folder/name
        path.write_text(json.dumps(record),encoding="utf-8")
        return path
    def test_valid_and_idempotent(self):
        x=event(); p=self.write(x); original=p.read_bytes()
        first=stage_day(self.root,DAY,self.out)
        self.assertEqual(first["staged"],1)
        self.assertEqual(first["signal_symbols"],["2330"])
        self.assertEqual(stage_day(self.root,DAY,self.out)["duplicate"],1)
        self.assertEqual(p.read_bytes(),original)
        row=self.out.db.execute("SELECT payload FROM handoff_outbox").fetchone()
        self.assertNotIn("outcome_post_t0",json.loads(row[0])["payload"])
    def test_unchanged_cache_rechecks_changed_source(self):
        path=self.write(event())
        seen={}
        self.assertEqual(stage_day(self.root,DAY,self.out,seen=seen)["staged"],1)
        self.assertEqual(stage_day(self.root,DAY,self.out,seen=seen)["duplicate"],1)
        changed=event()
        changed["line_sent"]=False
        path.write_text(json.dumps(changed,indent=4),encoding="utf-8")
        self.assertEqual(stage_day(self.root,DAY,self.out,seen=seen)["unsent"],1)

    def test_bad_missing_unsent(self):
        x=event();del x["line_flex_v3_snapshot"];self.write(x)
        x=event("6166");x["line_sent"]=False;self.write(x,"6166")
        self.write(event("2317"),"9999")
        x=event("2454");x["line_retry_key"]=str(uuid.uuid4());self.write(x,"2454")
        y=stage_day(self.root,DAY,self.out)
        self.assertEqual((y["valid"],y["invalid"],y["unsent"]),(0,3,1))
    def test_day_mismatch(self):
        x=event();x["date"]="2026-12-16";self.write(x)
        self.assertEqual(stage_day(self.root,DAY,self.out)["invalid"],1)
    def test_delivery_ack_retry(self):
        self.write(event());stage_day(self.root,DAY,self.out)
        class Bad:
            def publish(self,e):raise OSError("timeout")
        with self.assertRaises(OSError):publish_pending(self.out,Bad(),1)
        with closing(Archive(":memory:")) as a:
            class Good:
                def publish(self,e):return receive(a,e)
            self.assertEqual(publish_pending(self.out,Good(),5),1)
            self.assertEqual(publish_pending(self.out,Good(),5),0)
            self.assertEqual(len(a.tracking_intents()),1)
            self.assertEqual(a.db.execute("select count(*) from events").fetchone()[0],1)
    def test_original_vcp_and_eod(self):
        from money_flow_delivery_receipt_v1 import make_receipt
        from datetime import datetime, timezone
        from money_flow_mailbox_v1 import SMOKE_ID
        self.write(event())
        items=[]
        for source,kind,retry in (("VCP","signal",str(uuid.uuid4())),
                                  ("F15","eod",str(uuid.uuid4())),
                                  ("F15","eod",SMOKE_ID.split(":")[1])):
            rec=make_receipt(source=source,kind=kind,day=DAY,retry=retry,
                published_at=datetime(2026,12,17,7,30,tzinfo=timezone.utc),
                messages=[event()["line_flex_v3_snapshot"]],
                event={"date":DAY,"stock_id":"2330","recognition_time":"09:30"})
            path=self.root/(retry+".json")
            path.write_text(json.dumps(rec),encoding="utf-8")
            items.append(path)
        y=stage_day(self.root,DAY,self.out,items)
        self.assertEqual((y["staged"],y["invalid"],y["signal_symbols"]),(3,1,["2330"]))
        with closing(Archive(":memory:")) as a:
            class Good:
                def publish(self,e):return receive(a,e)
            self.assertEqual(publish_pending(self.out,Good(),5),3)
            self.assertEqual(len(a.tracking_intents()),1)
            self.assertEqual(a.db.execute("select count(*) from events").fetchone()[0],3)
    def test_limit(self):
        with self.assertRaises(ValueError):publish_pending(self.out,None,101)

if __name__=="__main__":unittest.main()
