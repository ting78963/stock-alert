import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import money_flow_worker_bridge_v1 as bridge


class BridgeTests(unittest.TestCase):
    def config(self):
        return {"MONEY_FLOW_PUBLISHER_ENABLED": "1", "MONEY_FLOW_FROM_DAY": "2026-12-20",
                "MONEY_FLOW_RELAY_URL": "https://example.invalid",
                "MONEY_FLOW_RELAY_PUBLISHABLE_KEY": "dummy",
                "MONEY_FLOW_PUBLISHER_UID": "dummy",
                "MONEY_FLOW_PUBLISHER_EMAIL": "dummy",
                "MONEY_FLOW_PUBLISHER_PASSWORD": "dummy"}

    def test_disabled_no_thread_or_files(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bridge.threading, "Thread") as thread:
            self.assertFalse(bridge.start_if_enabled(Path(d), {}))
            thread.assert_not_called()
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_incomplete_config_fails_closed(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bridge.threading, "Thread") as thread:
            self.assertFalse(bridge.start_if_enabled(Path(d), {"MONEY_FLOW_PUBLISHER_ENABLED":"1"}))
            thread.assert_not_called()

    def test_start_is_async_and_receipt_path_inherited(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bridge, "_thread", None), patch.object(bridge.threading, "Thread") as thread:
            env = self.config()
            self.assertTrue(bridge.start_if_enabled(Path(d), env))
            thread.return_value.start.assert_called_once()
            self.assertEqual(env["MONEY_FLOW_RECEIPT_DIR"], str(Path(d).resolve() / "money_flow" / "receipts"))
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_archive_only_after_durable_stage(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research"))
        from money_flow_delivery_receipt_v1 import make_receipt, save_receipt
        from money_flow_handoff_v1 import Outbox
        from uuid import uuid4
        from contextlib import closing
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            receipts, archive = root / "in", root / "archive"
            receipt = make_receipt(source="F15", kind="eod", day="2026-12-17",
                retry=str(uuid4()), messages=[{"type":"flex","altText":"test",
                "contents":{"type":"bubble"}}])
            save_receipt(receipts, receipt)
            with closing(Outbox(root / "out.sqlite")) as out:
                bridge.archive_staged_receipts(receipts, archive, out)
                self.assertEqual(len(list(receipts.glob("*.json"))), 1)
                out.stage("DELIVERY", receipt)
                bridge.archive_staged_receipts(receipts, archive, out)
                self.assertEqual(len(list(receipts.glob("*.json"))), 0)
                self.assertEqual(len(list(archive.glob("*.json"))), 1)
                self.assertEqual(out.db.execute("SELECT count(*) FROM handoff_outbox").fetchone()[0], 1)

    def test_conflicting_receipt_root_rejected(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bridge.threading, "Thread") as thread:
            env = self.config()
            env["MONEY_FLOW_RECEIPT_DIR"] = "other"
            self.assertFalse(bridge.start_if_enabled(Path(d), env))
            thread.assert_not_called()


if __name__ == "__main__":
    unittest.main()
