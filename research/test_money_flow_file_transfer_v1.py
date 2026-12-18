from contextlib import closing
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import tempfile
import unittest
import uuid

from money_flow_delivery_receipt_v1 import make_receipt
from money_flow_file_transfer_v1 import export_receipt, import_receipt_file
from money_flow_signal_archive_v1 import Archive, TPE, stamp
from money_flow_windows_v1 import bootstrap


class FileTransferTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.surface = self.root / "研究機"
        self.earlier = datetime.now(timezone.utc) - timedelta(hours=1)
        self.day = self.earlier.astimezone(TPE).date().isoformat()
        self.rec = self.earlier.astimezone(TPE).strftime("%H:%M:%S")
        self.card = {"type":"flex","altText":"offline fixture","contents":{"type":"bubble"}}
        self.source = self.root / "source.json"
        self.envelope = self.root / "transfer.json"
        self.vcp = make_receipt(source="VCP",kind="signal",day=self.day,retry=str(uuid.uuid4()),
            messages=[self.card],event={"date":self.day,"stock_id":"2330","recognition_time":self.rec},
            published_at=self.earlier)

    def export(self, kind, row, dest=None):
        self.source.write_text(json.dumps(row), encoding="utf-8")
        return export_receipt(kind, self.source, dest or self.envelope)

    def test_late_and_repeat_import_b_vcp_same_stock(self):
        bootstrap(self.surface)
        self.export("DELIVERY", self.vcp)
        before = self.envelope.read_bytes()
        before_import = datetime.now(timezone.utc)
        first = import_receipt_file(self.surface, self.envelope)
        self.assertEqual(import_receipt_file(self.surface, self.envelope), first)
        b = {"schema":"b_signal_event_v1","signal_class":"A","date":self.day,
                "stock_id":"2330","recognition_time":self.rec,"live_known_time":self.rec,
                "line_sent":True,"flex_v3_sent":True,"flex_v3_sent_at_utc":self.earlier.isoformat(),
                "line_retry_key":str(uuid.uuid5(uuid.NAMESPACE_URL,f"b-signal:{self.day}|2330|A|{self.rec}")),
                "line_flex_v3_snapshot":self.card,"LINE_TOKEN":"never-copy","future_outcome":123}
        second=self.root/"second.json"
        self.export("B",b,second)
        self.assertNotIn("never-copy",second.read_text(encoding="utf-8"))
        self.assertNotIn("future_outcome",second.read_text(encoding="utf-8"))
        import_receipt_file(self.surface, second)
        with closing(Archive(self.surface/"research.sqlite")) as a:
            self.assertEqual(a.events_as_of(self.day,self.earlier),[])
            rows=a.events_as_of(self.day,datetime.now(timezone.utc))
            self.assertEqual(len(rows),2)
            self.assertTrue(all(row["received_at"]>=stamp(before_import) for row in rows))
            self.assertEqual(len(a.tracking_intents()),1)
        self.assertEqual(self.envelope.read_bytes(),before)

    def test_tamper_and_missing_db_fail_closed(self):
        self.export("DELIVERY", self.vcp)
        with self.assertRaises(ValueError):
            import_receipt_file(self.surface,self.envelope)
        self.assertFalse(self.surface.exists())
        bootstrap(self.surface)
        row=json.loads(self.envelope.read_bytes())
        row["payload"]["symbol"]="6166"
        self.envelope.write_text(json.dumps(row),encoding="utf-8")
        with self.assertRaises(ValueError):
            import_receipt_file(self.surface,self.envelope)
        with closing(Archive(self.surface/"research.sqlite")) as a:
            self.assertEqual(a.events_as_of(self.day,datetime.now(timezone.utc)),[])
        with self.assertRaises(ValueError):
            export_receipt("DELIVERY", self.source, self.envelope)

    def test_report_archive_only(self):
        bootstrap(self.surface)
        report=make_receipt(source="F15",kind="eod",day=self.day,retry=str(uuid.uuid4()),
                              messages=[self.card,self.card],total=2,published_at=self.earlier)
        self.export("DELIVERY",report)
        import_receipt_file(self.surface,self.envelope)
        import_receipt_file(self.surface,self.envelope)
        with closing(Archive(self.surface/"research.sqlite")) as a:
            self.assertEqual(len(a.events_as_of(self.day,datetime.now(timezone.utc),include_eod=True)),2)
            self.assertEqual(a.tracking_intents(),[])
