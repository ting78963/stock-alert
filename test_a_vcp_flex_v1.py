# -*- coding: utf-8 -*-
"""Offline regression checks: approved B card stays unchanged; VCP is presentation-only."""
import copy
import math
import unittest
from a_vcp_flex_v1 import build_vcp_flex
from line_signal_notifier_v3 import build_flex


class VcpFlexTests(unittest.TestCase):
    def setUp(self):
        self.e = dict(stock_id="6150", name="測試股票", date="2026-11-12",
                      recognition_time="09:26:00", pivot=77.5, price=78.4,
                      change_pct=1.82, vol_ratio=2.66, volume_zhang=8824,
                      osc_label="OSC +0.70 ▲",
                      indicator_labels=["週KD✦ 黃金交叉", "5、20MA✦ 黃金交叉 day1"])

    def test_vcp_pivot_price_and_delta(self):
        card = build_vcp_flex(self.e)
        body = card["contents"]["body"]["contents"]
        data = str(body)
        self.assertIn("77.5 元", data)
        self.assertIn("78.4 元", data)
        self.assertIn("+0.90 元", data)
        self.assertIn("+1.16%", data)
        self.assertIn("#E87900", data)
        self.assertIn("週KD✦ 黃金交叉", data)
        self.assertNotIn("買進", data)
        self.assertNotIn("VCP", data)
        self.assertIn("V 突破確認", data)
        self.assertIn("辨識來源：V", data)

    def test_approved_color_contrast(self):
        card = build_vcp_flex(self.e)
        body = card["contents"]["body"]["contents"]
        price_panels = next(n for n in body if n.get("type") == "box" and n.get("layout") == "horizontal" and n.get("spacing") == "sm")
        for panel in price_panels["contents"]:
            self.assertEqual(panel["backgroundColor"], "#FFFFFF")
            self.assertEqual(panel["contents"][1]["color"], "#E87900")
        self.assertTrue(any(n.get("backgroundColor") == "#E87900" and n["contents"][0]["color"] == "#FFFFFF" for n in body if isinstance(n, dict) and n.get("type") == "box" and n.get("layout") == "vertical"))

    def test_nonfinite_price_fails_closed(self):
        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                self.e["pivot"] = value
                with self.assertRaises(ValueError):
                    build_vcp_flex(self.e)

    def test_intraday_volume_reference_is_visible_but_not_a_gate(self):
        e = dict(self.e, volume_zhang=468, vcp={
            "pivot":98.4, "price":99.5, "trigger_volume_zhang":249,
            "daily_reference_volume_zhang":1383, "today_volume_zhang":468,
            "avg5_required_zhang":1574.9, "volume_ratio_5d":0.416,
            "volume_14_remaining_zhang":1106.9, "volume_14_reached":False,
            "original_analyzer_just_broke":False,
        })
        card = build_vcp_flex(e)
        text = str(card)
        for expected in ("當前分時成交量門檻：249 張", "累積成交量：468 張",
                         "前5日均量1.4倍參考：1,574.9 張", "目前量能倍率：0.42 倍",
                         "距原1.4倍參考量尚差：1,106.9 張（非觸發條件）",
                         "原始1.4 倍 V 確認：否"):
            self.assertIn(expected, text)

    def test_b_original_is_unchanged(self):
        e = dict(signal_class="A", stock_id="6150", stock_name="測試股票",
                 recognition_time="09:26:00", recognition_source="VCP")
        before = copy.deepcopy(build_flex(e))
        build_vcp_flex(self.e)
        self.assertEqual(before, build_flex(e))
        self.assertIn("量化趨勢辨識", str(before))
        self.assertIn("辨識來源：V", str(before))
        self.assertEqual(e["recognition_source"], "VCP")

    def test_below_pivot_not_called_breakout(self):
        self.e["price"] = 76.5
        text = str(build_vcp_flex(self.e))
        self.assertIn("回落至突破價下方", text)
        self.assertNotIn("↗ 已突破 Pivot", text)

    def test_missing_pivot_fails_closed(self):
        self.e.pop("pivot")
        with self.assertRaises(ValueError):
            build_vcp_flex(self.e)


if __name__ == "__main__":
    unittest.main()
