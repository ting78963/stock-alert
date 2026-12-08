import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from abc_buy_flex import abc_buy_flex, format_buy_text
from line_indicator_flex_preview_v1 import enrich_preview
from line_signal_notifier_v2 import render as render_text_fallback
from line_signal_notifier_v3 import CARD, add_market_data_to_flex, build_flex
from research.monthly_maintenance_report_v1 import build_flex as build_maintenance_flex


def walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


def texts(node):
    return [item["text"] for item in walk(node)
            if item.get("type") == "text" and isinstance(item.get("text"), str)]


def includes_text(node, wanted):
    return wanted in texts(node)


def flex_event(signal_class="A"):
    return {
        "date": "2026-12-07",
        "stock_id": "2330",
        "stock_name": "台積電",
        "signal_class": signal_class,
        "recognition_time": "10:12:00",
        "recognition_source": "FLOW",
    }


def market_db(path):
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE chip_concentration_latest (
            stock_id TEXT PRIMARY KEY, trade_date TEXT, concentration_1d REAL,
            concentration_3d REAL, concentration_5d REAL)""")
        conn.execute("""CREATE TABLE stock_month_revenue_latest (
            stock_id TEXT PRIMARY KEY, revenue_period TEXT, revenue REAL,
            yoy_pct REAL, mom_pct REAL, months_high INTEGER, high_since_2013 INTEGER,
            first_observed_date TEXT, day_n INTEGER, data_updated_date TEXT, source TEXT)""")
        conn.execute("INSERT INTO chip_concentration_latest VALUES (?,?,?,?,?)",
                     ("2330", "2026-12-04", -7.74, 0, 5.50))
        conn.execute("INSERT INTO stock_month_revenue_latest VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     ("2330", "2026-10", 250000000000, 28.60, -12.30,
                      27, 1, "2026-12-05", 3, "2026-12-07", "MOPS"))


def market_flex(signal_class, hint):
    event = flex_event(signal_class)
    indicators = {
        "osc": 0.08, "osc_delta": 0.03, "weekly_kd": "golden_cross",
        "ma_cross_day": 1, "ma_prepare": False, "ma20_first_above": True,
        "strong_buy": True,
        "quality": {"status": "EVALUATED", "hint": hint},
    }
    return enrich_preview(build_flex(event), indicators)


def smallest_vertical_section(flex, title):
    candidates = [
        node for node in walk(flex)
        if node.get("type") == "box" and node.get("layout") == "vertical"
        and includes_text(node, title)
    ]
    return min(candidates, key=lambda node: len(json.dumps(node, ensure_ascii=False)))


class FlexCopyTests(unittest.TestCase):
    def test_profile_names_descriptions_and_statistics_are_preserved(self):
        expected = {
            "P1": ("日內動能型", "+10%", "約3日", "7日內", "約+17%"),
            "A": ("穩定延伸型", "+10%", "約4日", "7日內", "約+17%"),
            "B": ("動能延伸型", "+15%", "約4日", "8日內", "約+23%"),
            "C": ("爆發波動型", "+20%", "約5日", "10日內", "約+21%"),
        }
        for cls, values in expected.items():
            with self.subTest(cls=cls):
                flex = build_flex(flex_event(cls))
                rendered = texts(flex)
                for value in values:
                    self.assertIn(value, rendered)
                self.assertIn(values[0], rendered)
                self.assertNotIn("BUY SIGNAL", flex["altText"])
                self.assertNotIn("立即買進", flex["altText"])
                self.assertIn("TREND SIGNAL", flex["altText"])
                self.assertIn("量化趨勢辨識", rendered)
                self.assertIn("QUANT TREND DETECTION", rendered)
                self.assertIn("歷史回測區間｜同類型歷史樣本統計・非個股預測", rendered)
                self.assertIn("歷史統計・非交易建議", rendered)
                self.assertIn("歷史統計不代表未來表現", rendered)
                payload_size = len(json.dumps(flex, ensure_ascii=False).encode("utf-8"))
                self.assertLess(payload_size, 50000)

    def test_p1_stat_is_neutral_and_single_line(self):
        flex = build_flex(flex_event("P1"))
        body_texts = texts(flex)
        self.assertIn("⚡ 當沖歷史統計 +1%｜66.8%", body_texts)
        self.assertNotIn("勝率", " ".join(body_texts))
        self.assertIn("歷史回測區間｜同類型歷史樣本統計・非個股預測", body_texts)
        matching = [n for n in walk(flex)
                    if n.get("type") == "text"
                    and n.get("text") == "⚡ 當沖歷史統計 +1%｜66.8%"]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0].get("wrap"), None)
        self.assertEqual(matching[0].get("size"), "sm")
        self.assertEqual(matching[0].get("weight"), "bold")
        self.assertEqual(matching[0].get("color"), "#D9A400")

    def test_quality_wording_does_not_claim_a_breakout(self):
        indicators = {
            "osc": 0.08, "osc_delta": 0.03, "weekly_kd": "golden_cross",
            "ma_cross_day": 1, "ma20_first_above": True, "strong_buy": True,
            "quality": {"status": "EVALUATED", "hint": "core"},
        }
        rendered = texts(enrich_preview(build_flex(flex_event()), indicators))
        self.assertIn("🔥 強勢辨識訊號 🔥", rendered)
        self.assertNotIn("強勢突破訊號", " ".join(rendered))
        self.assertNotIn("強勢買進訊號", " ".join(rendered))

    def test_three_individual_styles_and_market_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sample.sqlite3"
            market_db(db)
            taiex = Path(tmp) / "taiex_daily.json"
            taiex.write_text(json.dumps({
                "schema": "taiex_daily_v1",
                "covered_through": "2026-12-04",
                "rows": [{"date": "2026-12-04", "close": 28000}],
            }), encoding="utf-8")
            with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(taiex)}):
                cards = {
                    "general": add_market_data_to_flex(market_flex("A", None), flex_event(), str(db)),
                    "core": add_market_data_to_flex(market_flex("A", "core"), flex_event(), str(db)),
                    "six": add_market_data_to_flex(market_flex("A", "six_advantage"), flex_event(), str(db)),
                }
            for style, flex in cards.items():
                with self.subTest(style=style):
                    all_text = texts(flex)
                    for expected in ("籌碼集中度", "10月營收", "12/05 取得",
                                     "🔥 27個月新高", "2013年以來新高",
                                     "YoY", "MoM", "OSC +0.08"):
                        self.assertIn(expected, all_text)
                    self.assertIn("強勢辨識訊號", " ".join(all_text))
            general = cards["general"]
            six = cards["six"]
            self.assertEqual(six["contents"]["body"]["backgroundColor"], "#801B2B")
            core_parts = cards["core"]["contents"]["body"]["contents"]
            self.assertEqual(core_parts[0].get("backgroundColor"), "#801B2B")
            self.assertEqual(core_parts[1].get("backgroundColor"), "#FFFFFF")
            self.assertIn("OSC +0.08", texts(cards["core"]))
            self.assertEqual(smallest_vertical_section(general, "籌碼集中度").get("backgroundColor"), None)
            self.assertEqual(smallest_vertical_section(general, "10月營收").get("backgroundColor"), None)
            six_chip = smallest_vertical_section(six, "籌碼集中度")
            six_revenue = smallest_vertical_section(six, "10月營收")
            self.assertNotIn("backgroundColor", six_chip)
            self.assertNotIn("backgroundColor", six_revenue)
            self.assertNotIn("#FFFFFF", [n.get("backgroundColor") for n in walk(six_chip)])
            six_percent_nodes = [n for n in walk({"chip": six_chip, "revenue": six_revenue})
                                 if n.get("type") == "text" and "%" in str(n.get("text"))]
            self.assertTrue(six_percent_nodes)
            self.assertTrue(all(n.get("color") == "#FFFFFF" for n in six_percent_nodes))
            self.assertTrue(all(n.get("weight") == "regular" for n in six_percent_nodes))
            normal_values = [n for n in walk(general)
                             if n.get("type") == "text" and n.get("text") == "-7.74%"]
            self.assertTrue(normal_values)
            self.assertEqual(normal_values[0].get("color"), "#16804A")
            self.assertEqual(normal_values[0].get("weight"), "regular")
            self.assertEqual(smallest_vertical_section(general, "籌碼集中度")
                             ["contents"][0]["contents"][0]["weight"], "regular")
        zero = [n for n in walk(general)
                if n.get("type") == "text" and n.get("text") == "+0.00%"]
        self.assertTrue(zero)
        self.assertEqual(zero[0].get("color"), "#8A8F98")

    def test_missing_and_stale_optional_data_remain_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sample.sqlite3"
            market_db(db)
            taiex = Path(tmp) / "taiex_daily.json"
            taiex.write_text(json.dumps({
                "schema": "taiex_daily_v1",
                "covered_through": "2026-12-03",
                "rows": [{"date": "2026-12-03", "close": 27900}],
            }), encoding="utf-8")
            with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(taiex)}):
                flex = add_market_data_to_flex(build_flex(flex_event()), flex_event(), str(db))
            self.assertNotIn("籌碼集中度", texts(flex))
            self.assertIn("10月營收", texts(flex))

    def test_maintenance_normal_report(self):
        chip = {"trade_date": "2026-12-04", "f10_coverage": {
            "symbols": 1447, "complete": 1435,
            "valid": {"concentration_1d": 1435, "concentration_3d": 1435,
                      "concentration_5d": 1435},
        }}
        revenue = {"symbols": 1447, "updated": 1444,
                   "period_counts": {"2026-10": 1244, "2026-11": 200},
                   "new_period_count": 200}
        flex = build_maintenance_flex(
            "2026-12-07", "已更新", chip, "已更新", revenue,
            completed_at="21:12", target_count=1447)
        rendered = texts(flex)
        self.assertIn("籌碼與基本面資料維護", rendered)
        self.assertIn("✓ 已更新", rendered)
        self.assertIn("資料交易日", rendered)
        self.assertIn("2026-12-04", rendered)
        self.assertIn("完整覆蓋率", rendered)
        self.assertEqual(rendered.count("99.17%"), 1)
        self.assertIn("10月營收", rendered)
        self.assertIn("11月營收", rendered)
        self.assertIn("今日新增月份", rendered)
        self.assertIn("200 檔", rendered)
        self.assertIn("部分股票缺值・不影響原有辨識流程", rendered)
        self.assertNotIn("更新失敗", rendered)

    def test_maintenance_partial_failure_is_not_reported_as_success(self):
        chip = {"trade_date": "2026-12-04", "f10_coverage": {
            "symbols": 1447, "complete": 1435,
            "valid": {"concentration_1d": 1435, "concentration_3d": 1435,
                      "concentration_5d": 1435},
        }}
        flex = build_maintenance_flex(
            "2026-12-07", "已更新", chip, "更新失敗", None,
            completed_at="21:12", revenue_error="timeout",
            revenue_last_valid_date="2026-12-06",
            revenue_old_data_retained=True, target_count=1447)
        rendered = texts(flex)
        self.assertIn("籌碼集中度異常", rendered)
        self.assertIn("月營收異常：timeout", rendered)
        self.assertIn("2026-12-06", rendered)
        self.assertIn("保留舊資料：是", rendered)
        self.assertTrue(any("部分更新失敗・不影響原有辨識流程" in value for value in rendered))
        self.assertNotIn("✓ 資料維護完成", rendered)

    def test_legacy_text_fallback_and_existing_preview_are_neutral(self):
        event = {
            "schema": "b_signal_event_v2", "date": "2026-12-07",
            "stock_id": "2330", "signal_class": "P1", "discovered_at": "09:00:00",
            "recognition_time": "10:12:00", "live_known_time": "10:13:00",
            "late_discovery": False, "a1_time": "09:20:00", "p1_time": "10:10:00",
            "post_p1_entry_time": "10:11:00",
        }
        fallback = render_text_fallback(event)
        self.assertIn("趨勢辨識訊號", fallback)
        self.assertNotIn("趨勢買進訊號", fallback)
        self.assertNotIn("買進", fallback)
        for cls in ("P1", "A", "B", "C"):
            card = abc_buy_flex({**flex_event(cls)})
            copy = " ".join(texts(card)) + card["altText"] + format_buy_text(flex_event(cls))
            for forbidden in ("BUY SIGNAL", "立即買進", "趨勢確認", "推薦買進"):
                self.assertNotIn(forbidden, copy)
            self.assertIn("量化趨勢辨識", copy)
            self.assertIn("QUANT TREND DETECTION", copy)


if __name__ == "__main__":
    unittest.main()
