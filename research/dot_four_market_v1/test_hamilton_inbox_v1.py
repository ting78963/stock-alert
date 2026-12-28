import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from hamilton_inbox_v1 import receive
from contract_v1 import Store


class InboxTests(unittest.TestCase):
    def test_receipt_is_durable_idempotent_and_private(self):
        class Transport:
            url = "https://example.invalid/rest/v1/dot_projection_v1"
            def request(self, url):
                return json.dumps([dict(id="00000000-0000-0000-0000-000000000001",
                    submitted_by="00000000-0000-0000-0000-000000000002",
                    message="test", available_at="2026-12-28T00:00:00+00:00",
                    source_ref="test")]).encode()
        with tempfile.TemporaryDirectory() as p:
            self.assertEqual(receive(p, Transport()), 1)
            self.assertEqual(receive(p, Transport()), 0)
            s = Store(Path(p)/"dashboard-outbox-v1.sqlite3", "READER")
            try:
                self.assertEqual(s.read(), [])
                row = s.read(brief=True)[0]
                self.assertEqual(row["payload"]["status"], "RECEIVED")
                self.assertNotIn("message", row["payload"])
            finally:
                s.close()
            db = sqlite3.connect(Path(p)/"hamilton-received-v1.sqlite3")
            try:
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("DELETE FROM received")
            finally:
                db.close()
