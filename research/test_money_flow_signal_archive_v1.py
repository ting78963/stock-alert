import tempfile
from pathlib import Path
import unittest
from money_flow_signal_archive_v1 import Archive

class SignalArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"archive.sqlite"
        self.a=Archive(self.path)
        self.flex={"type":"flex","altText":"研究測試","contents":{"type":"bubble","body":{"type":"box","layout":"vertical","contents":[]}}}
    def tearDown(self):
        self.a.close()
        self.tmp.cleanup()
    def put(self, event_id="b", source="B", kind="signal", symbol="2330",
            signal_at="2026-12-17T09:30:00+08:00", received_at="2026-12-17T09:31:00+08:00", flex=None):
        return self.a.capture(event_id=event_id,source=source,kind=kind,symbol=symbol,
             signal_at=signal_at,received_at=received_at,flex=self.flex if flex is None else flex)
    def test_b_and_vcp_share_one_intent(self):
        self.assertEqual(self.put(),(True,True))
        self.assertEqual(self.put("v","VCP"),(True,False))
        self.assertEqual(len(self.a.tracking_intents()),1)
        self.assertEqual(len(self.a.events_as_of("2026-12-17","2026-12-17T10:00:00+08:00")),2)
    def test_vcp_first(self):
        self.assertEqual(self.put("v","VCP"),(True,True))
        self.assertEqual(self.put(),(True,False))
    def test_eod_never_tracks(self):
        self.assertEqual(self.put("vreport","VCP","eod",None,"2026-12-17T15:30:00+08:00","2026-12-17T15:31:00+08:00"),(True,False))
        self.assertEqual(self.a.tracking_intents(),[])
        self.assertEqual(self.a.events_as_of("2026-12-17","2026-12-17T16:00:00+08:00"),[])
        self.assertEqual(len(self.a.events_as_of("2026-12-17","2026-12-17T16:00:00+08:00",include_eod=True)),1)
    def test_as_of_late_arrival(self):
        self.put()
        self.assertEqual(self.a.events_as_of("2026-12-17","2026-12-17T09:30:30+08:00"),[])
        self.assertEqual(self.a.events_as_of("2026-12-17","2026-12-17T09:31:00+08:00")[0]["flex"],self.flex)
    def test_restart_duplicate(self):
        self.put()
        self.a.close()
        self.a=Archive(self.path)
        self.assertEqual(self.put(received_at="2026-12-17T10:00:00+08:00"),(False,False))
        self.assertEqual(len(self.a.tracking_intents()),1)
    def test_conflicting_id_rollback(self):
        self.put()
        with self.assertRaises(ValueError):
            self.put(symbol="6166")
        self.assertEqual(len(self.a.tracking_intents()),1)
    def test_next_day_new_intent(self):
        self.put()
        self.assertEqual(self.put("b2",signal_at="2026-12-18T09:30:00+08:00",received_at="2026-12-18T09:31:00+08:00"),(True,True))
    def test_other_signal_archived_without_intent(self):
        self.assertEqual(self.put(source="P1"),(True,False))
    def test_envelope_rejected(self):
        with self.assertRaises(ValueError):
            self.put(flex={"to":"do-not-save","messages":[self.flex]})
    def test_future_received_rejected(self):
        with self.assertRaises(ValueError):
            self.put(received_at="2026-12-17T09:29:00+08:00")
        self.assertEqual(self.a.tracking_intents(),[])
if __name__=="__main__": unittest.main()
