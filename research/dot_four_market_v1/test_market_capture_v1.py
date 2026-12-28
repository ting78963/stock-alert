import json
import tempfile
import unittest
from pathlib import Path
from evidence_archive_v1 import Archive
from market_capture_v1 import capture, export_inputs


class CaptureTests(unittest.TestCase):
    def test_observed_now_not_market_day_and_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            source = p / "bars.json"
            source.write_text(json.dumps([dict(symbol="2330", day="2026-12-28",
                open=100, high=110, low=90, close=105)]), encoding="utf-8")
            clock = lambda: "2026-12-29T00:00:00.000000+00:00"
            archive = Archive(p / "archive.sqlite3", clock)
            try:
                self.assertEqual(capture(archive, source, "bar", "fixture", clock), 1)
                self.assertEqual(capture(archive, source, "bar", "fixture", clock), 0)
                self.assertEqual(archive.export()["bars"][0]["available_at"], clock())
                export_inputs(archive, p / "inputs")
                self.assertTrue((p / "inputs" / "bars.json").exists())
                self.assertFalse((p / "inputs" / "proofs.json").exists())
            finally:
                archive.close()
