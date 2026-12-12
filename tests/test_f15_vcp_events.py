import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import f15_eod_signal_report as f15
import f15_trajectory_store as trajectory


class F15VcpEventTests(unittest.TestCase):
    day = "2026-12-08"

    def test_p1_and_vcp_same_stock_are_both_in_independent_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            event_dir = root / "b" / self.day / "2330"
            event_dir.mkdir(parents=True)
            (event_dir / "p1_signal_event.json").write_text(json.dumps({
                "date": self.day, "stock_id": "2330", "stock_name": "台積電",
                "signal_class": "P1", "recognition_time": "10:00:00",
                "discovered_at": "10:00:00", "line_sent": True,
            }), encoding="utf-8")
            vcp_root = root / "vcp"
            vcp_root.mkdir()
            (vcp_root / f"{self.day}.json").write_text(json.dumps({
                self.day + "|2330": {
                    "schema": "vcp_signal_event_v1", "date": self.day,
                    "stock_id": "2330", "name": "台積電", "signal_class": "VCP",
                    "recognition_time": "10:05:00", "discovered_at": "10:05:00",
                    "recognition_price": 100.0, "price": 100.0, "pivot": 99.0,
                    "volume_zhang": 900, "line_sent": True,
                }
            }), encoding="utf-8")
            bars = [{"minute": t, "close": p} for t, p in (("10:00", 99.5), ("10:05", 100.0), ("13:30", 101.0))]
            engine = {
                "find_key": lambda: ("offline", None),
                "adapt": lambda raw, day, sid: bars,
                "fetch": lambda key, sid, day: [],
                "fetch_prev": lambda key, sid, day: (None, 98.0, 1.0),
            }
            out = root / "out"
            with (patch.object(f15, "EVENTS", root / "b"),
                  patch.object(f15, "VCP_EVENTS", vcp_root),
                  patch.object(f15, "OUT", out),
                  patch.object(f15.runpy, "run_path", return_value=engine)):
                report = f15.build_report(self.day)
                msg = f15.flex(report)
            self.assertEqual(report["total"], 2)
            self.assertEqual(report["unique_stock_count"], 1)
            self.assertEqual(report["trajectory_total"], 1)
            self.assertEqual(report["counts"]["P1"], 1)
            self.assertEqual(report["counts"]["VCP"], 1)
            self.assertEqual([r["signal_class"] for r in report["rows"]], ["P1", "VCP"])
            encoded = json.dumps(msg, ensure_ascii=False)
            self.assertIn("V 不重複", encoded)
            self.assertIn("盤後辨識統計", encoded)
            for old_copy in ("VCP", "BUY SIGNAL", "買進"):
                self.assertNotIn(old_copy, encoded)
            self.assertIn("訊號 2 筆", encoded)
            self.assertIn("不重複 1 檔", encoded)

    def test_vcp_only_report_does_not_require_p1_trajectory(self):
        with patch.object(trajectory.f15, "reg", return_value=(None, {
            "dates": {self.day: {"total": 1, "trajectory_total": 0}}
        })), patch.object(trajectory.f15, "load_events", return_value=[]), \
             patch.object(trajectory.f15, "has_unsent_signal_events", return_value=False):
            self.assertTrue(trajectory.report_and_trajectory_complete(self.day))


if __name__ == "__main__":
    unittest.main()
