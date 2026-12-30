import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from brief_ingest_v1 import ingest, publish_briefs
from engine import digest
from evidence_archive_v1 import Archive
from pull_brief_candidate_v1 import pull_ingest

GENERATED = "2026-12-29T00:54:00.000000+00:00"
ACCEPTED = "2026-12-29T00:55:00.000000+00:00"


def source(path, transport=True):
    a = Archive(path, lambda: ACCEPTED)
    card = dict(type="flex", altText="2026-12-29 08:55 盤前簡報")
    version = "fixture:" + digest(card)
    if transport:
        messages = [card]
        a.append("brief-transport:2026-12-29:" + digest(card), "brief_transport",
                 dict(day="2026-12-29", card=card, messages=messages, messages_sha256=digest(messages),
                      version=version, source_ref="fixture", accepted_at=ACCEPTED))
    a.brief(day="2026-12-29", flex=card, generated_at=GENERATED, published_at=ACCEPTED,
            source_ref="fixture", version=version, target=60)
    a.close()


class IngestTests(unittest.TestCase):
    def test_local_receipt_time_and_dedup(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d); source(p / "source.db")
            now = "2026-12-29T00:57:00.000000+00:00"
            a = Archive(p / "local.db", lambda: now)
            try:
                self.assertEqual(ingest(p / "source.db", a, lambda: now), 1)
                self.assertEqual(ingest(p / "source.db", a, lambda: now), 0)
                publish_briefs(a, p / "out")
                b = json.loads((p / "out/briefs.json").read_text(encoding="utf8"))["2026-12-29"]
                self.assertEqual(b["available_at"], now)
                self.assertEqual(b["source_available_at"], ACCEPTED)
            finally: a.close()

    def test_late_receipt_cannot_be_used_preopen(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d); source(p / "source.db")
            now = "2026-12-29T01:01:00.000000+00:00"
            a = Archive(p / "local.db", lambda: now)
            try:
                ingest(p / "source.db", a, lambda: now)
                publish_briefs(a, p / "out")
                self.assertEqual(json.loads((p / "out/briefs.json").read_text(encoding="utf8")), {})
            finally: a.close()

    def test_missing_transport_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d); source(p / "source.db", transport=False)
            a = Archive(p / "local.db", lambda: ACCEPTED)
            try:
                with self.assertRaisesRegex(ValueError, "transport missing"):
                    ingest(p / "source.db", a, lambda: ACCEPTED)
            finally: a.close()

    def test_ssh_staging_checks_integrity_without_network(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d); source(p / "source.db")
            c = sqlite3.connect(p / "source.db")
            rows = c.execute("SELECT id,kind,available_at,digest,payload FROM evidence "
                             "WHERE kind IN ('brief','brief_transport')").fetchall()
            c.close()
            def fake(cmd, **kw):
                self.assertIn("StrictHostKeyChecking=yes", cmd)
                self.assertIn("mode=ro", kw["input"].decode())
                return SimpleNamespace(returncode=0, stdout=json.dumps(rows).encode())
            a = Archive(p / "local.db", lambda: ACCEPTED)
            try:
                args = ("user@host", "key", "hosts", "/var/data/stock-alert/brief.db",
                        "2026-12-29", a)
                self.assertEqual(pull_ingest(*args, clock=lambda: ACCEPTED, run=fake), 1)
                self.assertEqual(pull_ingest(*args, clock=lambda: ACCEPTED, run=fake), 0)
                rows[0] = (*rows[0][:3], "bad", rows[0][4])
                with self.assertRaisesRegex(ValueError, "integrity"):
                    pull_ingest(*args, clock=lambda: ACCEPTED, run=fake)
            finally: a.close()


if __name__ == "__main__": unittest.main()
