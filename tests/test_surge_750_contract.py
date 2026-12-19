"""SURGE lot floor is independent of F10 quality, EVG OR and FLOW."""
import unittest
from datetime import datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from fugle_a_scanner_v2_4 import Scanner


class Surge750Contract(unittest.TestCase):
    def setUp(self):
        self.scanner = Scanner.__new__(Scanner)
        self.scanner.adapter = Mock()
        self.scanner.adapter.has_complete_f10_cache_only.return_value = True
        self.scanner.adapter.estimated_vr5_parts.return_value = (.5, 600, 1000, [])
        self.now = datetime(2026, 12, 18, 9, 30, tzinfo=ZoneInfo("Asia/Taipei"))
        self.day = self.now.date().isoformat()

    def decide(self, volume):
        return self.scanner.snapshot_surge_decision(
            {"stock_id": "2330", "date": self.day, "total_volume": volume},
            self.day, self.now,
        )

    def test_lots_below_floor(self):
        for lots in (0, 500, 749, 749.999):
            self.assertEqual(self.decide(lots)[:2],
                             ("FAIL", "CUMULATIVE_LOTS_BELOW_750"))
        self.scanner.adapter.has_complete_f10_cache_only.assert_not_called()
        self.scanner.adapter.estimated_vr5_parts.assert_not_called()

    def test_lots_at_floor_and_above(self):
        for lots in (750, 751, 999, 1000):
            status, reason, metrics = self.decide(lots)
            self.assertEqual((status, reason), ("PASS", "OR_A_THRESHOLD_MET"))
            self.assertEqual(metrics["cumulative_lots"], lots)

    def test_evg5_at_boundary_only(self):
        self.scanner.adapter.estimated_vr5_parts.return_value = (.5, 600, 1200, [])
        status, _, metrics = self.decide(750)
        self.assertEqual(status, "PASS")
        self.assertEqual(metrics["estimated_vr5"], 2.5)
        self.assertLess(metrics["evg1"], 2.5)

    def test_evg1_at_boundary_only(self):
        self.scanner.adapter.estimated_vr5_parts.return_value = (.5, 1200, 600, [])
        status, _, metrics = self.decide(750)
        self.assertEqual(status, "PASS")
        self.assertLess(metrics["estimated_vr5"], 2.5)
        self.assertEqual(metrics["evg1"], 2.5)

    def test_both_ratios_below_threshold(self):
        self.scanner.adapter.estimated_vr5_parts.return_value = (.5, 601, 601, [])
        self.assertEqual(self.decide(750)[:2], ("FAIL", "OR_A_THRESHOLD_NOT_MET"))

    def test_f10_cache_required(self):
        self.scanner.adapter.has_complete_f10_cache_only.return_value = False
        self.assertEqual(self.decide(750)[:2],
                         ("UNKNOWN", "F10_CACHE_MISS_NO_HISTORY_FALLBACK"))
        self.scanner.adapter.estimated_vr5_parts.assert_not_called()

    def test_invalid_metrics_stay_unknown(self):
        self.scanner.adapter.estimated_vr5_parts.return_value = (0, 600, 600, [])
        self.assertEqual(self.decide(750)[:2], ("UNKNOWN", "F10_METRIC_UNDEFINED"))

    def test_invalid_volume_stays_unknown(self):
        for lots in (-1, float("nan"), float("inf"), None, "bad"):
            self.assertEqual(self.decide(lots)[:2], ("UNKNOWN", "SNAPSHOT_VOLUME_INVALID"))
        self.scanner.adapter.has_complete_f10_cache_only.assert_not_called()


if __name__ == "__main__":
    unittest.main()
