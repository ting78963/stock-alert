import tempfile
import unittest
import uuid
from pathlib import Path
from money_flow_signal_archive_v1 import Archive
from money_flow_b_receipt_v1 import capture_b_success

class BReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.a=Archive(Path(self.tmp.name)/"x.sqlite")
        self.event={"schema":"b_signal_event_v2","date":"2026-12-17","stock_id":"2330","signal_class":"P1","recognition_time":"09:30","live_known_time":"09:31","line_sent":True,"flex_v3_sent":True,"flex_v3_sent_at_utc":"2026-12-17T01:32:00+00:00","line_retry_key":str(uuid.uuid5(uuid.NAMESPACE_URL,"b-signal:2026-12-17|2330|P1|09:30")),"line_flex_v3_snapshot":{"type":"flex","altText":"原始","contents":{"type":"bubble"}},"line_indicator_snapshot_v1":{"quality":1},"outcome_post_t0":{"gain":99}}
    def tearDown(self):
        self.a.close();self.tmp.cleanup()
    def capture(self):
        return capture_b_success(self.a,self.event,received_at="2026-12-17T09:34:00+08:00")
    def test_original_and_subtype(self):
        self.assertEqual(self.capture(),(True,True))
        row=self.a.events_as_of("2026-12-17","2026-12-17T09:34:00+08:00")[0]
        self.assertEqual(row["flex"],self.event["line_flex_v3_snapshot"])
        self.assertEqual(row["context"]["signal_class"],"P1")
        self.assertEqual(row["context"]["line_indicator_snapshot_v1"],{"quality":1})
        self.assertNotIn("outcome_post_t0",row["context"])
    def test_late_import_not_visible_at_send_time(self):
        self.capture()
        self.assertEqual(self.a.events_as_of("2026-12-17","2026-12-17T09:32:00+08:00"),[])
    def test_no_duplicate(self):
        self.capture();self.assertEqual(self.capture(),(False,False))
    def test_no_unsent(self):
        self.event["line_sent"]=False
        with self.assertRaises(ValueError): self.capture()
    def test_no_missing_snapshot(self):
        del self.event["line_flex_v3_snapshot"]
        with self.assertRaises(KeyError): self.capture()
    def test_no_wrong_retry(self):
        self.event["line_retry_key"]="wrong"
        with self.assertRaises(ValueError): self.capture()
    def test_no_future_publication(self):
        self.event["flex_v3_sent_at_utc"]="2026-12-17T01:35:00+00:00"
        with self.assertRaises(ValueError): self.capture()
    def test_report_day_can_precede_publication(self):
        self.a.capture(event_id="report",source="F15",kind="eod",signal_at="2026-12-18T15:30:00+08:00",received_at="2026-12-18T15:31:00+08:00",trade_day="2026-12-17",flex=self.event["line_flex_v3_snapshot"])
        self.assertEqual(self.a.events_as_of("2026-12-17","2026-12-17T23:00:00+08:00",include_eod=True),[])
        self.assertEqual(len(self.a.events_as_of("2026-12-17","2026-12-18T16:00:00+08:00",include_eod=True)),1)
if __name__=="__main__": unittest.main()
