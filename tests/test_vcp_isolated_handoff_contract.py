"""Isolated A handoff checks for the current independent VCP volume trigger."""
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import fugle_a_scanner_v2_4 as a
from vcp_scan_once_adapter import VcpScanOnceRuntime


class VcpIsolatedHandoffContract(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 23, 9, 30, tzinfo=ZoneInfo("Asia/Taipei"))
        self.day, self.symbol = self.now.date().isoformat(), "3714"
        prices = [90, 110] * 10 + [96, 104] * 10 + [99, 100] * 10
        self.bars = [a.DailyBar((self.now.date() - timedelta(days=60-i)).isoformat(), p, 300.0)
                     for i, p in enumerate(prices)]
        self.meta = {"market": "TSE", "securityType": "01", "industry": "26"}

    def evaluate(self, price, volume, time="09:30"):
        # Independent runtime per observation avoids carrying future fixture state backwards.
        runtime = VcpScanOnceRuntime(lambda: self.now)
        row = {"stock_id": self.symbol, "name": "TEST", "date": self.day,
               "close": price, "change_rate": price - 100, "total_volume": volume}
        return runtime.evaluate(row, self.bars, self.meta, volume / 300, 4,
                                recognition_time=time + ":00")

    def test_time_band_volume_boundaries(self):
        # Prior-20 average 300; reference 450; rounded bands 81, 248, 450.
        for time, threshold in (("09:30", 81), ("10:00", 248), ("12:00", 450)):
            with self.subTest(time=time):
                below = self.evaluate(103, threshold - 1, time)
                at = self.evaluate(103, threshold, time)
                self.assertEqual(below["status"], "FAIL", below)
                self.assertFalse(below["proposals"])
                self.assertEqual(at["status"], "PASS", at)
                self.assertEqual(at["intraday_trigger"]["trigger_volume_zhang"], threshold)
                self.assertEqual(len(at["proposals"]), 1)

    def test_legacy_14x_and_800_are_not_handoff_gates(self):
        result = self.evaluate(103, 81)
        self.assertEqual(result["status"], "PASS", result)
        self.assertFalse(result["vcp_state"]["justBroke"])
        self.assertFalse(result["intraday_trigger"]["volume_14_reached"])
        self.assertTrue(self.evaluate(103, 419)["proposals"])
        self.assertTrue(self.evaluate(103, 800)["proposals"])
        self.assertFalse(self.evaluate(99, 81)["proposals"])

    def test_failed_bridge_retries_then_deduplicates_below_800(self):
        scanner = a.Scanner.__new__(a.Scanner)
        scanner.state = {"discovered": {}}
        scanner.layered_a_enabled = True
        calls = []

        def bridge(payload):
            calls.append(payload)
            if len(calls) == 1:
                raise RuntimeError("simulated bridge failure")
            return {"http_status": 200, "body": {"ok": True,
                    "key": self.day + "|" + self.symbol, "launched": True}}

        scanner.bridge_send = bridge

        def hit(volume):
            decision = self.evaluate(103, volume)
            proposal = dict(decision["proposals"][0])
            # Match the production scan_once handoff payload construction.
            proposal["vcp"] = {"pivot": decision["vcp_state"]["pivot"], "price": 103,
                               "volume_zhang": volume, **decision["intraday_trigger"]}
            return proposal

        with patch.object(a, "save_json_atomic"), patch.object(a, "append_event"):
            with self.assertRaisesRegex(RuntimeError, "simulated bridge failure"):
                scanner.handoff_hit(hit(81), self.day)
            self.assertNotIn(self.symbol, scanner.state.get("vcp_handed", {}).get(self.day, {}))
            self.assertFalse(self.evaluate(99, 81)["proposals"])
            self.assertTrue(scanner.handoff_hit(hit(81), self.day))
            self.assertIn(self.symbol, scanner.state["vcp_handed"][self.day])
            self.assertFalse(scanner.handoff_hit(hit(82), self.day))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["vcp"]["volume_zhang"], 81)


if __name__ == "__main__":
    unittest.main()
