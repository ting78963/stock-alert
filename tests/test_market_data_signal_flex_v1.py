from __future__ import annotations

import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo
import tempfile
import unittest
from pathlib import Path

from line_signal_notifier_v3 import (
    add_market_data_to_flex, build_flex, market_data_lines,
)
from line_indicator_flex_preview_v1 import enrich_preview
from research.monthly_maintenance_report_v1 import (
    build_flex as build_maintenance_flex, daily_tick,
)


def _event(hint=None):
    return {
        "date": "2026-12-07", "stock_id": "2330", "stock_name": "台積電",
        "signal_class": "A", "recognition_time": "10:12:00",
    }


def _texts(node):
    if isinstance(node, dict):
        out = [node["text"]] if node.get("type") == "text" else []
        for key, value in node.items():
            if key != "text":
                out.extend(_texts(value))
        return out
    if isinstance(node, list):
        return [value for item in node for value in _texts(item)]
    return []


def _db(path, *, chip=True, revenue=True, future=False, nulls=False):
    with sqlite3.connect(path) as conn:
        if chip:
            conn.execute("""CREATE TABLE chip_concentration_latest(
                stock_id TEXT PRIMARY KEY, trade_date TEXT NOT NULL,
                concentration_1d REAL, concentration_3d REAL, concentration_5d REAL)""")
            values = (None, None, None) if nulls else (-7.74, 3.70, 5.50)
            conn.execute("INSERT INTO chip_concentration_latest VALUES(?,?,?,?,?)",
                         ("2330", "2026-12-04", *values))
        if revenue:
            conn.execute("""CREATE TABLE stock_month_revenue_latest(
                stock_id TEXT PRIMARY KEY, revenue_period TEXT, revenue REAL,
                yoy_pct REAL, mom_pct REAL, months_high INTEGER, high_since_2013 INTEGER,
                first_observed_date TEXT, day_n INTEGER, data_updated_date TEXT, source TEXT)""")
            if nulls:
                row = ("2330", None, None, None, None, None, None, None, None,
                       "2026-12-07", "MOPS_T21_SII")
            else:
                first = "2026-12-08" if future else "2026-12-05"
                updated = "2026-12-08" if future else "2026-12-07"
                row = ("2330", "2026-10", 42000000000, 28.6, 12.3, 27, 1,
                       first, 3, updated, "MOPS_T21_SII")
            conn.execute("INSERT INTO stock_month_revenue_latest VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         row)


class SignalMarketDataFlexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="signal-market-data-")
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "market.sqlite3"
        _db(self.db)

    def test_reads_latest_values_and_observed_day_fields(self):
        lines = market_data_lines(_event(), self.db)
        self.assertEqual(lines, [
            "籌碼集中度 2026-12-04｜1日 -7.74%｜3日 +3.70%｜5日 +5.50%",
            "月營收 2026-10｜YoY +28.60%｜MoM +12.30%",
            "🔥 27個月新高｜2013年以來新高",
            "首次取得 2026-12-05｜Day 3",
        ])

    def test_market_data_panel_is_before_action_for_all_quality_styles(self):
        base = build_flex(_event())
        hints = (None, "core", "six_advantage")
        for hint in hints:
            indicators = {"quality": {"status": "EVALUATED", "hint": hint}}
            styled = enrich_preview(base, indicators)
            enriched = add_market_data_to_flex(styled, _event(), self.db)
            rendered = _texts(enriched)
            self.assertTrue(any(x.startswith("籌碼集中度 ") for x in rendered))
            self.assertTrue(any(x.startswith("月營收 2026-10") for x in rendered))
            self.assertLess(rendered.index("籌碼集中度 2026-12-04｜1日 -7.74%｜3日 +3.70%｜5日 +5.50%"),
                            rendered.index("▲   立即買進"))

    def test_missing_database_is_fail_open_and_card_is_unchanged(self):
        base = build_flex(_event())
        missing = Path(self.temp.name) / "missing.sqlite3"
        self.assertEqual(market_data_lines(_event(), missing), [])
        self.assertEqual(add_market_data_to_flex(base, _event(), missing), base)

    def test_null_values_are_omitted_not_rendered_as_zero(self):
        empty = Path(self.temp.name) / "empty.sqlite3"
        _db(empty, nulls=True)
        self.assertEqual(market_data_lines(_event(), empty), [])

    def test_future_revenue_observation_is_omitted_but_prior_chip_remains(self):
        future = Path(self.temp.name) / "future.sqlite3"
        _db(future, future=True)
        lines = market_data_lines(_event(), future)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("籌碼集中度 "))
        self.assertFalse(any("月營收" in line for line in lines))

    def test_combined_report_waits_until_both_modules_are_done_or_failed(self):
        state = Path(self.temp.name) / "maintenance.json"
        calls = {"chip": 0, "revenue": 0, "send": 0}

        def chip():
            calls["chip"] += 1
            return {"f10_coverage": {"symbols": 1, "valid": {}}}

        def revenue():
            calls["revenue"] += 1
            raise RuntimeError("isolated synthetic failure")

        def sender(card):
            calls["send"] += 1
            self.assertIn("MOPS 官方開放資料", "\\n".join(_texts(card)))
            return True

        for minute, tick in ((0, 0), (5, 300)):
            result = daily_tick(
                datetime(2026, 12, 7, 21, minute,
                    tzinfo=ZoneInfo("Asia/Taipei")),
                state_path=state, is_trading_day=lambda day: True,
                chip_update=chip, revenue_update=revenue, sender=sender,
                clock=lambda value=tick: value,
            )
            self.assertEqual(result, "module_retry")
            self.assertEqual(calls["send"], 0)

        result = daily_tick(
            __import__("datetime").datetime(2026, 12, 7, 21, 10,
                tzinfo=__import__("zoneinfo").ZoneInfo("Asia/Taipei")),
            state_path=state, is_trading_day=lambda day: True,
            chip_update=chip, revenue_update=revenue, sender=sender,
            clock=lambda: 600,
        )
        self.assertEqual(result, "reported")
        self.assertEqual(calls, {"chip": 1, "revenue": 3, "send": 1})

    def test_combined_maintenance_flex_identifies_mops_and_both_modules(self):
        card = build_maintenance_flex(
            "2026-12-07", "已更新",
            {"f10_coverage": {"symbols": 1447, "valid": {
                "concentration_1d": 1435, "concentration_3d": 1435,
                "concentration_5d": 1435}}},
            "已更新", {"symbols": 1447, "updated": 1444, "pending": 3,
                       "target_period": "2026-10"},
        )
        rendered = "\n".join(_texts(card))
        self.assertIn("籌碼與基本面資料維護", rendered)
        self.assertIn("MOPS 官方開放資料", rendered)
        self.assertIn("籌碼集中度（SnowyOwl）", rendered)
        self.assertIn("1／3／5日有效資料", rendered)
        self.assertIn("月營收", rendered)


if __name__ == "__main__":
    unittest.main()
