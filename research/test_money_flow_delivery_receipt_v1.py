import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from uuid import uuid4

# CI discovers research tests with root and research imports.
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from money_flow_delivery_receipt_v1 import make_receipt,save_receipt,capture_if_enabled
from money_flow_delivery_import_v1 import import_receipt
from money_flow_signal_archive_v1 import Archive
import a_vcp_line_notify_v1 as v
import f15_eod_signal_report as f
import vcp_eod_watchlist_v1 as e

def card(i):
    return {"type":"flex","altText":str(i),"contents":{"type":"bubble","body":{"type":"box","layout":"vertical","contents":[]}}}

class Response:
    status = 200
    def __enter__(self):return self
    def __exit__(self,*a):pass
    def read(self):return b'{}'

class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/"receipts"
        self.env=patch.dict(os.environ,{"MONEY_FLOW_RECEIPT_DIR":str(self.root),"LINE_CHANNEL_ACCESS_TOKEN":"fake","LINE_TO_ID":"fake"})
        self.env.start();self.addCleanup(self.env.stop)
        self.day=datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        self.receipt_args=dict(source="F15",kind="eod",day=self.day,retry=str(uuid4()),messages=[card(1)])
        self.event={"date":self.day,"stock_id":"2330","name":"stock","recognition_time":"00:00:00","price":11,"pivot":10}
    def files(self):
        return sorted(self.root.glob("*.json"))
    def test_disabled(self):
        with patch.dict(os.environ,{"MONEY_FLOW_RECEIPT_DIR":""}):
            self.assertFalse(capture_if_enabled(**self.receipt_args))
        self.assertFalse(self.root.exists())
    def test_immutable_and_conflict(self):
        r=make_receipt(**self.receipt_args)
        self.assertTrue(save_receipt(self.root,r))
        self.assertFalse(save_receipt(self.root,make_receipt(**self.receipt_args)))
        with self.assertRaises(ValueError):save_receipt(self.root,{**r,"messages":[card(2)]})
        self.assertEqual(json.loads(self.files()[0].read_text()),r)
    def test_no_space(self):
        with patch("money_flow_delivery_receipt_v1.shutil.disk_usage",return_value=type("D",(),{"free":0})()):
            self.assertFalse(capture_if_enabled(**self.receipt_args))
        self.assertEqual(self.files(),[])
    def test_vcp_original(self):
        sent={}
        with patch.object(v,"build_vcp_flex",return_value=card(1)),patch.object(v.urllib.request,"urlopen",return_value=Response()) as req:
            self.assertTrue(v.notify_once(self.event,sent))
            payload=json.loads(req.call_args.args[0].data)
        r=json.loads(self.files()[0].read_text())
        self.assertEqual(r["messages"],payload["messages"])
        self.assertNotIn("to",r)
        self.assertEqual(r["symbol"],"2330")
    def test_vcp_409_not_evidence(self):
        with patch.object(v,"build_vcp_flex",return_value=card(1)),patch.object(v.urllib.request,"urlopen",side_effect=HTTPError("https://example.invalid",409,"dup",{},None)):
            self.assertTrue(v.notify_once(self.event,{})) # preserve existing behavior
        self.assertEqual(self.files(),[])
    def test_f15_partial_success(self):
        exc=HTTPError("https://example.invalid",500,"error",{},__import__("io").BytesIO(b"error"))
        with patch.object(f,"flex_messages",return_value=[card(1),card(2)]),patch.object(f.urllib.request,"urlopen",side_effect=[Response(),exc]):
            with self.assertRaises(RuntimeError):f.send({"date":self.day})
        self.assertEqual(len(self.files()),1)
        r=json.loads(self.files()[0].read_text())
        self.assertEqual((r["offset"],r["total"],r["messages"]),(0,2,[card(1)]))
    def test_vcp_eod_batch_and_409(self):
        marker=Path(self.tmp.name)/"marker"
        exc=HTTPError("https://example.invalid",409,"dup",{"x-line-accepted-request-id":"fake"},None)
        with patch.object(e,"build_flex",return_value=[card(i) for i in range(6)]),patch.object(v.urllib.request,"urlopen",side_effect=[Response(),exc]):
            self.assertTrue(e.send_once({"day":self.day},marker))
        self.assertEqual(len(self.files()),1)
        r=json.loads(self.files()[0].read_text())
        self.assertEqual((r["offset"],r["total"],len(r["messages"])),(0,6,5))
    def test_send_isolated_from_receipt_failure(self):
        with patch.object(v,"build_vcp_flex",return_value=card(1)),patch.object(v.urllib.request,"urlopen",return_value=Response()),patch("money_flow_delivery_receipt_v1.save_receipt",side_effect=OSError):
            self.assertTrue(v.notify_once(self.event,{}))
        self.assertEqual(self.files(),[])
    def test_import_as_of_and_no_eod_tracking(self):
        arch=Archive(Path(self.tmp.name)/"archive.db");self.addCleanup(arch.close)
        r=make_receipt(**self.receipt_args)
        pub=datetime.fromisoformat(r["published_at"]);arrival=pub+timedelta(seconds=3)
        self.assertEqual(import_receipt(arch,r,received_at=arrival),[(True,False)])
        self.assertEqual(arch.events_as_of(self.day,pub,include_eod=True),[])
        self.assertEqual(len(arch.events_as_of(self.day,arrival,include_eod=True)),1)
        self.assertEqual(import_receipt(arch,r,received_at=arrival+timedelta(seconds=1)),[(False,False)])
        self.assertEqual(arch.tracking_intents(),[])
    def test_vcp_shares_b_tracking(self):
        arch=Archive(Path(self.tmp.name)/"archive.db");self.addCleanup(arch.close)
        r=make_receipt(source="VCP",kind="signal",day=self.day,retry=str(uuid4()),messages=[card(1)],event=self.event)
        pub=datetime.fromisoformat(r["published_at"])
        arch.capture(event_id="B:1",source="B",kind="signal",symbol="2330",signal_at=r["signal_at"],received_at=pub,flex=card(2))
        self.assertEqual(import_receipt(arch,r,received_at=pub),[(True,False)])
        self.assertEqual(len(arch.tracking_intents()),1)

if __name__=="__main__":unittest.main()
