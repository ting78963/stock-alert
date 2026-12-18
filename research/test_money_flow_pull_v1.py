from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path
import tempfile
import unittest
import uuid

from money_flow_delivery_receipt_v1 import make_receipt
from money_flow_handoff_v1 import pack
from money_flow_pull_v1 import pull_pending
from money_flow_signal_archive_v1 import Archive, TPE
from money_flow_windows_v1 import bootstrap


class PullTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "研究機"
        bootstrap(self.root)
        self.t = datetime.now(timezone.utc) - timedelta(minutes=5)
        self.day = self.t.astimezone(TPE).date().isoformat()
        self.rec = self.t.astimezone(TPE).strftime("%H:%M:%S")
        self.card = {"type":"flex","altText":"fixture","contents":{"type":"bubble"}}

    def env(self, symbol="2330", eod=False):
        source, kind = ("F15","eod") if eod else ("VCP","signal")
        e = make_receipt(source=source,kind=kind,day=self.day,retry=str(uuid.uuid4()),
                         messages=[self.card],published_at=self.t,
                         event=None if eod else {"date":self.day,"stock_id":symbol,
                                                "recognition_time":self.rec})
        return pack("DELIVERY", e)

    def rows(self):
        with closing(Archive(self.root/"research.sqlite")) as a:
            return a.events_as_of(self.day,datetime.now(timezone.utc),include_eod=True), a.tracking_intents()

    def test_offline_retry_and_lost_ack_preserve_availability(self):
        item=self.env()
        queue=[item]
        def fetch(): return queue[0] if queue else None
        def failed_ack(ack):
            self.assertEqual(len(self.rows()[0]),1)
            raise TimeoutError("synthetic lost ack")
        with self.assertRaises(TimeoutError):
            pull_pending(self.root,fetch,failed_ack)
        original=self.rows()[0][0]["received_at"]
        def ack(value):
            queue.pop(0)
            return value
        self.assertEqual(pull_pending(self.root,fetch,ack),{"status":"EMPTY","acknowledged":1})
        rows, intents=self.rows()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["received_at"],original)
        self.assertEqual(len(intents),1)
        self.assertEqual(queue,[])

    def test_bounded_batch_and_archive_only(self):
        queue=[self.env(),self.env(eod=True),self.env("6166")]
        def fetch(): return queue[0] if queue else None
        def ack(value):
            self.assertEqual(value["transfer_id"],queue[0]["transfer_id"])
            queue.pop(0)
            return value
        self.assertEqual(pull_pending(self.root,fetch,ack,limit=2),{"status":"LIMIT","acknowledged":2})
        self.assertEqual(len(self.rows()[1]),1)
        self.assertEqual(len(queue),1)
        self.assertEqual(pull_pending(self.root,fetch,ack),{"status":"EMPTY","acknowledged":1})
        self.assertEqual(len(self.rows()[1]),2)

    def test_bad_input_or_ack_is_not_silently_skipped(self):
        item=self.env()
        broken={**item,"digest":"0"*64}
        called=[]
        with self.assertRaises(ValueError):
            pull_pending(self.root,lambda:broken,lambda a:called.append(a))
        self.assertEqual(called,[])
        self.assertEqual(self.rows()[0],[])
        with self.assertRaises(ValueError):
            pull_pending(self.root,lambda:item,lambda a:{"status":"ACK"})
        self.assertEqual(len(self.rows()[0]),1)
        with self.assertRaises(ValueError):
            pull_pending(self.root,lambda:item,lambda a:a)
        self.assertEqual(len(self.rows()[0]),1)

    def test_no_fetch_until_initialized(self):
        called=[]
        with self.assertRaises(ValueError):
            pull_pending(self.root/"missing",lambda:called.append(1),lambda a:a)
        self.assertEqual(called,[])
        with self.assertRaises(ValueError):
            pull_pending(self.root,lambda:called.append(1),lambda a:a,limit=0)
        self.assertEqual(called,[])
