import json
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from money_flow_delivery_receipt_v1 import make_receipt
from money_flow_handoff_v1 import Outbox, receive
from money_flow_render_relay_v1 import configured_mailbox, relay_round, receipt_groups
from money_flow_signal_archive_v1 import Archive
from test_money_flow_publisher_once_v1 import event, DAY

TODAY="2026-12-18"


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.state=self.root/"state"
        self.state.mkdir()
        self.receipts=self.root/"receipts"
        self.receipts.mkdir()
        self.spool=self.root/"out.sqlite"
        self.out=Outbox(self.spool)
        self.archive=Archive(self.root/"surface.sqlite")
        self.sent=[]
    def tearDown(self):
        self.archive.close()
        self.out.close()
        self.tmp.cleanup()
    def write_b(self, symbol, day=DAY):
        r=event(symbol)
        r.update(date=day,flex_v3_sent_at_utc=day+"T01:32:00+00:00",
                 line_retry_key=str(uuid.uuid5(uuid.NAMESPACE_URL,
                    "b-signal:"+day+"|"+symbol+"|P1|09:30")))
        folder=self.state/"b_live_runner_v2_p1"/day/symbol
        folder.mkdir(parents=True,exist_ok=True)
        (folder/"p1_signal_event.json").write_text(json.dumps(r),encoding="utf8")
    def write_receipt(self, source, kind, day=DAY):
        r=make_receipt(source=source,kind=kind,day=day,retry=str(uuid.uuid4()),
            published_at=datetime.fromisoformat(day+"T07:30:00+00:00"),
            messages=[event()["line_flex_v3_snapshot"]],
            event={"date":day,"stock_id":"2330","recognition_time":"09:30"})
        (self.receipts/(source+"-"+r["retry"]+".json")).write_text(json.dumps(r),encoding="utf8")
    def publish(self, env):
        self.sent.append(env["transfer_id"])
        return receive(self.archive,env)
    def run_round(self, day=TODAY, mailbox=None, limit=20, start=DAY):
        return relay_round(self.state,self.receipts,start,day,self.out,
                           mailbox or self,limit=limit)
    def test_empty_does_not_publish(self):
        self.assertEqual(self.run_round()["cloud_published"],0)
        self.assertEqual(self.sent,[])
    def test_new_real_card_then_late_receipt_and_dedupe(self):
        self.write_b("2330")
        self.assertEqual(self.run_round(DAY)["cloud_published"],1)
        self.write_b("6166",TODAY)
        self.write_receipt("VCP","signal")
        self.write_receipt("F15","eod")
        self.assertEqual(self.run_round()["cloud_published"],3)
        self.assertEqual(self.run_round()["cloud_published"],0)
        self.assertEqual(len(self.archive.tracking_intents()),2)
        self.assertEqual(self.archive.db.execute("SELECT count(*) FROM events").fetchone()[0],4)
    def test_disconnect_and_restart(self):
        self.write_b("2330")
        class Fail:
            def publish(self,e):raise OSError("offline")
        with self.assertRaises(OSError):self.run_round(mailbox=Fail())
        self.out.close()
        self.out=Outbox(self.spool)
        self.assertEqual(self.run_round()["cloud_published"],1)
        self.assertEqual(self.run_round()["cloud_published"],0)
    def test_bounded_delivery(self):
        self.write_b("2330")
        self.write_b("6166")
        self.assertEqual(self.run_round(limit=1)["pending"],1)
        self.assertEqual(self.run_round(limit=1)["pending"],0)
    def test_receipt_after_midnight_no_b_folder(self):
        self.write_receipt("F15","eod")
        self.assertEqual(self.run_round()["cloud_published"],1)
        self.assertEqual(len(self.archive.tracking_intents()),0)
    def test_late_previous_day_card(self):
        self.run_round()
        self.write_b("2330",DAY)
        self.assertEqual(self.run_round()["cloud_published"],1)
    def test_disabled_no_credentials_and_separate_principals(self):
        with patch("money_flow_render_relay_v1.scoped_mailbox") as create:
            with self.assertRaises(ValueError):configured_mailbox({})
            with self.assertRaises(ValueError):configured_mailbox({"MONEY_FLOW_PUBLISHER_ENABLED":"1"})
            from money_flow_render_relay_v1 import ENV_KEYS
            env={k:"not-empty" for k in ENV_KEYS}
            env.update(MONEY_FLOW_PUBLISHER_ENABLED="1",MONEY_FLOW_RELAY_UID="not-empty")
            with self.assertRaises(ValueError):configured_mailbox(env)
            create.assert_not_called()
    def test_cursor_cannot_silently_change_start(self):
        self.run_round()
        with self.assertRaises(ValueError):self.run_round(start=TODAY)
    def test_bound_receipts(self):
        for i in range(2):(self.receipts/str(i)).write_text("x")
        with patch("money_flow_render_relay_v1.MAX_RECEIPTS",1):
            with self.assertRaises(ValueError):receipt_groups(self.receipts,DAY,TODAY)

if __name__=="__main__":
    unittest.main()
