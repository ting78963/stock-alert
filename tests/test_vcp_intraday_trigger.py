import json
import sys
import tempfile
import types
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

# Scanner imports these production-only integrations; the tests are isolated.
gate = types.ModuleType("twse_session_gate_v1")
gate.is_scheduled_open = lambda day: True
sys.modules.setdefault("twse_session_gate_v1", gate)
group = types.ModuleType("group_limit_up")
group.monitor_loop = lambda *args, **kwargs: None
sys.modules.setdefault("group_limit_up", group)

import fugle_a_scanner_v2_4 as a
from vcp_scan_once_adapter import VcpScanOnceRuntime


class VcpIntradayTriggerTests(unittest.TestCase):
    day = "2026-12-08"

    @staticmethod
    def bars():
        end = date.fromisoformat("2026-12-07")
        dates = [(end - timedelta(days=59 - i)).isoformat() for i in range(60)]
        closes = [92.0] * 60
        for i in range(1, 21):
            closes[i] = 90.0 if i % 2 else 100.0
        for i in range(21, 41):
            closes[i] = 94.0 if i % 2 else 96.0
        for i in range(41, 60):
            closes[i] = 98.1 if i % 2 else 98.4
        # Prior-20 mean is 922.03; last-five mean is 1124.93.
        prior20 = [854.3966666667] * 15 + [1124.93] * 5
        vols = [900.0] * 40 + prior20
        return [a.DailyBar(dates[i], closes[i], vols[i]) for i in range(60)]

    def evaluate(self, hm, price, volume):
        clock = lambda: datetime.fromisoformat(self.day + "T" + hm + ":00+08:00")
        rt = VcpScanOnceRuntime(clock, {})
        row = {"date": self.day, "stock_id": "6166", "name": "凌華",
               "close": price, "total_volume": volume, "change_rate": 1.0}
        return rt.evaluate(row, self.bars(), {"symbol": "6166"}, volume / 1124.93, 0,
                           recognition_time=hm + ":00")

    def test_time_band_thresholds_and_boundaries(self):
        self.assertEqual(VcpScanOnceRuntime.intraday_volume_threshold(922.03, "09:59"), (1383, 249))
        self.assertEqual(VcpScanOnceRuntime.intraday_volume_threshold(922.03, "10:00"), (1383, 761))
        self.assertEqual(VcpScanOnceRuntime.intraday_volume_threshold(922.03, "11:59"), (1383, 761))
        self.assertEqual(VcpScanOnceRuntime.intraday_volume_threshold(922.03, "12:00"), (1383, 1383))

    def test_6166_intraday_trigger_does_not_fake_original_14x(self):
        decision = self.evaluate("09:39", 99.5, 468)
        self.assertEqual(decision["status"], "PASS", decision)
        self.assertTrue(decision["vcp_state"]["s1"] > decision["vcp_state"]["s2"] > decision["vcp_state"]["s3"])
        self.assertFalse(decision["vcp_state"]["justBroke"], "raw analyze_vcp 1.4x must remain false")
        self.assertEqual(decision["intraday_trigger"]["daily_reference_volume_zhang"], 1383)
        self.assertEqual(decision["intraday_trigger"]["trigger_volume_zhang"], 249)
        self.assertAlmostEqual(decision["intraday_trigger"]["avg5_required_zhang"], 1574.902)
        self.assertFalse(decision["intraday_trigger"]["volume_14_reached"])
        self.assertEqual(decision["proposals"][0]["source"], "VCP")

    def test_price_and_volume_are_both_required(self):
        self.assertEqual(self.evaluate("09:39", 98.5, 434)["status"], "FAIL")
        self.assertEqual(self.evaluate("09:39", 99.5, 248)["status"], "FAIL")
        self.assertEqual(self.evaluate("10:00", 99.5, 760)["status"], "FAIL")
        self.assertEqual(self.evaluate("10:00", 99.5, 761)["status"], "PASS")
        self.assertEqual(self.evaluate("12:00", 99.5, 1382)["status"], "FAIL")
        self.assertEqual(self.evaluate("12:00", 99.5, 1383)["status"], "PASS")

    def test_missing_clock_or_history_is_unknown(self):
        rt = VcpScanOnceRuntime(lambda: datetime.fromisoformat(self.day + "T09:39:00+08:00"), {})
        row = {"date": self.day, "stock_id": "6166", "close": 99.5, "total_volume": 500}
        self.assertEqual(rt.evaluate(row, self.bars()[:19], {"symbol": "6166"}, 0, 0)["status"], "UNKNOWN")
        self.assertEqual(self.evaluate("bad", 99.5, 500)["status"], "UNKNOWN")

    def test_pivot_track_starts_independently_and_raw_vcp_state_remains(self):
        clock = lambda: datetime.fromisoformat(self.day + "T09:39:00+08:00")
        rt = VcpScanOnceRuntime(clock, {})
        row = {"date": self.day, "stock_id": "6166", "name": "凌華",
               "close": 99.5, "total_volume": 468, "change_rate": 1.0}
        decision = rt.evaluate(row, self.bars(), {"symbol": "6166"}, 0.416, 0, "09:39:00")
        self.assertEqual(decision["vcp_state"]["pivot"], 98.4)
        self.assertEqual(decision["pivot_track"]["breakoutDate"], self.day)
        restored = VcpScanOnceRuntime(clock, rt.export_state())
        self.assertTrue(restored.has_active_track("6166"))

    def test_nonfinite_volume_unknown_and_handoff_below_800(self):
        rows = self.bars()
        rows[-1].volume_zhang = float("nan")
        row = {"date": self.day, "stock_id": "6166", "close": 99.5, "total_volume": 468}
        rt = VcpScanOnceRuntime(lambda: datetime.fromisoformat(self.day + "T09:39:00+08:00"), {})
        self.assertEqual(rt.evaluate(row, rows, {"symbol": "6166"}, 0, 0, "09:39:00")["status"], "UNKNOWN")
        scanner = a.Scanner.__new__(a.Scanner)
        scanner.state = {"discovered": {}}
        scanner.layered_a_enabled = True
        scanner.bridge_url = "mock://worker"
        scanner.bridge_send = lambda p: {"http_status": 200, "body": {"ok": True,
            "key": p["date"] + "|" + p["stock_id"], "launched": True}}
        hit = {"code": "6166", "source": "VCP", "name": "凌華", "volRatio": .416,
               "chgPct": 1, "vcp": {"pivot": 98.4, "price": 99.5, "volume_zhang": 468}}
        with patch.object(a, "save_json_atomic"), patch.object(a, "append_event"):
            self.assertTrue(scanner.handoff_hit(hit, self.day))
            self.assertFalse(scanner.handoff_hit(hit, self.day))

    def test_missing_prior5_reference_does_not_block_intraday_trigger(self):
        bars = self.bars()
        for bar in bars[-5:]:
            bar.volume_zhang = 0
        rt = VcpScanOnceRuntime(lambda: datetime.fromisoformat(self.day + "T09:39:00+08:00"), {})
        row = {"date": self.day, "stock_id": "6166", "close": 99.5, "total_volume": 468}
        result = rt.evaluate(row, bars, {"symbol": "6166"}, None, 0, "09:39:00")
        self.assertEqual(result["status"], "PASS")
        self.assertIsNone(result["proposals"][0]["rawVr5"])
        self.assertIsNone(result["intraday_trigger"].get("avg5_required_zhang"))

    def test_actual_scan_once_hands_off_vcp_below_flow_liquidity(self):
        clock = datetime.fromisoformat(self.day + "T09:39:00+08:00")
        bars = self.bars()
        row = {"date":self.day, "stock_id":"6166", "name":"凌華", "close":99.5,
               "total_volume":468, "change_rate":1.0, "total_amount":1_000_000}
        class Adapter:
            meta_cache = {"6166":{"symbol":"6166","market":"TSE","securityType":"01","industry":"26"}}
            def snapshot(self): return [dict(row)]
            def daily_history_local_ready(self, symbol, day): return list(bars)
        scanner = a.Scanner.__new__(a.Scanner)
        scanner.adapter = Adapter()
        scanner.selector = a.StrongSelector(track_path=None)
        scanner.state = {"discovered":{}, "layered_vcp_state":{}}
        scanner.layered_a_enabled = True
        scanner.bridge_url = "mock://worker"
        scanner.already_sent = lambda day, symbol: False
        scanner.snapshot_surge_decision = lambda *args: ("FAIL", "not part of fixture", {})
        scanner.apply_wait_data_results = lambda: None
        payloads = []
        def mock_bridge(payload):
            payloads.append(payload)
            return {"http_status":200,"body":{"ok":True,"key":payload["date"]+"|"+payload["stock_id"],"launched":True}}
        scanner.bridge_send = mock_bridge
        with patch.object(a, "now_tw", return_value=clock), \
             patch.object(a, "save_json_atomic"), patch.object(a, "append_event"):
            selected = scanner.scan_once()
        self.assertEqual(len(selected), 1, selected)
        self.assertEqual(selected[0]["source"], "VCP")
        self.assertEqual(payloads[0]["source"], "VCP")
        self.assertEqual(payloads[0]["vcp"]["trigger_volume_zhang"], 249)
        self.assertEqual(payloads[0]["vcp"]["volume_zhang"], 468)


if __name__ == "__main__":
    unittest.main()
