from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch
from zoneinfo import ZoneInfo

from line_signal_notifier_v3 import (
    add_market_data_to_flex, build_flex, market_data_lines, market_data_sections,
)
from line_indicator_flex_preview_v1 import enrich_preview
from research.latest_market_data_v1 import sync_revenue_latest
from research.monthly_maintenance_report_v1 import (
    MAX_ATTEMPTS, RETRY_SECONDS, build_flex as build_maintenance_flex, daily_tick,
)
from research.snowyowl_chip_artifact_transport_v1 import coverage_summary


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _texts(node):
    return [x["text"] for x in _walk(node) if x.get("type") in ("text", "span") and "text" in x]


def _event():
    return {"date": "2026-12-07", "stock_id": "2330", "stock_name": "台積電",
            "signal_class": "A", "recognition_time": "10:12:00"}


def _market_db(path, *, chip_day="2026-12-04", chip=(-7.74, 3.70, 5.50),
               period="2026-10", yoy=28.6, mom=12.3, months_high=27,
               high_since=1, first_seen="2026-12-05", updated="2026-12-07"):
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE chip_concentration_latest(
            stock_id TEXT PRIMARY KEY, trade_date TEXT NOT NULL,
            concentration_1d REAL, concentration_3d REAL, concentration_5d REAL)""")
        conn.execute("INSERT INTO chip_concentration_latest VALUES(?,?,?,?,?)",
                     ("2330", chip_day, *chip))
        conn.execute("""CREATE TABLE stock_month_revenue_latest(
            stock_id TEXT PRIMARY KEY, revenue_period TEXT, revenue REAL,
            yoy_pct REAL, mom_pct REAL, months_high INTEGER, high_since_2013 INTEGER,
            first_observed_date TEXT, day_n INTEGER, data_updated_date TEXT, source TEXT)""")
        conn.execute("INSERT INTO stock_month_revenue_latest VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     ("2330", period, 42000000000, yoy, mom, months_high, high_since,
                      first_seen, 3, updated, "MOPS_T21_SII"))


def _taiex_store(path, *, covered="2026-12-06", rows=("2026-12-04",)):
    path.write_text(json.dumps({
        "schema": "taiex_daily_v1",
        "covered_through": covered,
        "rows": [{"date": day, "close": 28000.0} for day in rows],
    }), encoding="utf-8")


def _revenue_package(day, rows):
    symbols = sorted(row["stock_id"] for row in rows)
    symbol_hash = hashlib.sha256(("\n".join(symbols) + "\n").encode("ascii")).hexdigest()
    canonical = json.dumps(rows, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), allow_nan=False).encode("utf-8")
    return {
        "schema": "month_revenue_latest_v1", "data_class": "PROVIDER_SNAPSHOT",
        "data_updated_date": day, "f10_symbol_count": len(symbols),
        "f10_symbols_sha256": symbol_hash, "rows_sha256": hashlib.sha256(canonical).hexdigest(),
        "rows": rows,
    }


def _revenue_row(sid, period, day, revenue, first_seen):
    year, month = (int(x) for x in period.split("-"))
    day_n = (datetime.fromisoformat(day).date() - datetime.fromisoformat(first_seen).date()).days + 1
    return {
        "stock_id": sid, "revenue_period": period, "revenue": revenue,
        "yoy_pct": 28.6, "mom_pct": 12.3, "months_high": 27,
        "high_since_2013": True, "first_observed_date": first_seen,
        "day_n": day_n, "data_updated_date": day, "source": "MOPS_T21_SII",
    }

class AdditionalMaintenanceIsolationTests(TestCase):
    def test_both_modules_fail_after_bounded_retries_and_report_once(self):
        import research.monthly_maintenance_report_v1 as module
        temp = __import__("tempfile").TemporaryDirectory(prefix="maintenance-fail-")
        self.addCleanup(temp.cleanup)
        calls = {"chip": 0, "revenue": 0, "send": 0}
        state_path = Path(temp.name) / "state.json"
        with patch.object(module, "MAX_ATTEMPTS", 1):
            result = daily_tick(
                datetime(2026, 12, 7, 21, 0, tzinfo=ZoneInfo("Asia/Taipei")),
                state_path=state_path, is_trading_day=lambda day: True,
                chip_update=lambda: (calls.update(chip=calls["chip"] + 1)
                                     or (_ for _ in ()).throw(TimeoutError())),
                revenue_update=lambda: (calls.update(revenue=calls["revenue"] + 1)
                                        or (_ for _ in ()).throw(RuntimeError("safe fake failure"))),
                sender=lambda card: (calls.update(send=calls["send"] + 1) or True),
                last_valid_reader=lambda name: "2026-12-04",
                target_count=3,
            )
        self.assertEqual(result, "failure_reported")
        self.assertEqual(calls, {"chip": 1, "revenue": 1, "send": 1})
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["modules"]["chip"]["status"], "pending")
        self.assertEqual(state["modules"]["revenue"]["status"], "pending")
        self.assertEqual(state["modules"]["chip"]["last_error"], "timeout")
        self.assertEqual(state["modules"]["revenue"]["last_error"], "isolated_module_failure")
        self.assertEqual(state["modules"]["chip"]["last_valid_date"], "2026-12-04")

    def test_report_send_failure_is_isolated_and_not_blindly_repeated(self):
        temp = __import__("tempfile").TemporaryDirectory(prefix="maintenance-send-fail-")
        self.addCleanup(temp.cleanup)
        state_path = Path(temp.name) / "state.json"
        args = dict(
            now=datetime(2026, 12, 7, 21, 0, tzinfo=ZoneInfo("Asia/Taipei")),
            state_path=state_path, is_trading_day=lambda day: False,
            chip_update=lambda: None,
            revenue_update=lambda: {"symbols": 1, "updated": 1},
            sender=lambda card: False,
        )
        self.assertEqual(daily_tick(**args), "completion_report_failed")
        self.assertEqual(daily_tick(**args), "report_already_attempted")



class MarketFlexTests(TestCase):
    def setUp(self):
        self.temp = __import__("tempfile").TemporaryDirectory(prefix="market-flex-final-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "market.sqlite3"
        self.taiex = self.root / "taiex.json"
        _market_db(self.db)
        _taiex_store(self.taiex)

    def test_chip_and_revenue_compact_sections_and_first_seen_not_day_n(self):
        with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
            sections = __import__("line_signal_notifier_v3").market_data_sections(_event(), self.db)
        rendered = _texts(sections)
        self.assertEqual(rendered[:6], [
            "籌碼集中度", "遽減 ❗", "12/04 資料", "1日", "-7.74%", "3日",
        ])
        self.assertIn("5日", rendered)
        self.assertIn("10月營收", rendered)
        self.assertIn("12/05 取得", rendered)
        self.assertNotIn("12/04 取得", rendered)
        self.assertIn("🔥 27個月新高｜2013年以來新高", rendered)
        self.assertIn("+28.60%", rendered)
        self.assertIn("+12.30%", rendered)
        self.assertFalse(any("Day" in value for value in rendered))

    def test_concentration_direction_labels_threshold_and_palette(self):
        cases = (
            ((20.0, 5.0, 0.0), "遽增 🔥", "#B4232C"),
            ((9.0, 4.0, 0.0), "遞增 ↗", "#B4232C"),
            ((0.0, 5.0, 20.0), "遽減 ❗", "#16804A"),
            ((0.0, 5.0, 9.0), "遞減 ↘", "#16804A"),
            ((10.0, 5.0, 0.0), "遽增 🔥", "#B4232C"),
            ((-2.0, -5.0, -12.0), "遽增 🔥", "#B4232C"),
        )
        for index, (values, label, color) in enumerate(cases):
            with self.subTest(values=values):
                db = self.root / f"direction-{index}.sqlite3"
                _market_db(db, chip=values)
                with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
                    sections = market_data_sections(_event(), db)
                chip = next(section for section in sections
                            if "籌碼集中度" in _texts(section))
                header = chip["contents"][0]
                self.assertEqual(_texts(header), [
                    "籌碼集中度", label, "12/04 資料",
                ])
                self.assertEqual(len(chip["contents"]), 2)
                self.assertEqual(header["justifyContent"], "space-between")
                self.assertEqual(len(header["contents"]), 2)
                title_group, date_node = header["contents"]
                self.assertEqual(title_group["type"], "box")
                self.assertEqual(title_group["layout"], "horizontal")
                self.assertEqual(title_group["flex"], 0)
                self.assertEqual(title_group["spacing"], "sm")
                self.assertEqual(
                    [node["text"] for node in title_group["contents"]],
                    ["籌碼集中度", label],
                )
                self.assertEqual(
                    [node["flex"] for node in title_group["contents"]], [0, 0]
                )
                marker = title_group["contents"][1]
                self.assertEqual(marker["size"], "xs")
                self.assertEqual(marker["weight"], "regular")
                self.assertFalse(marker["wrap"])
                self.assertEqual(marker["color"], color)
                self.assertEqual(date_node["text"], "12/04 資料")
                self.assertEqual(date_node["flex"], 0)
                self.assertEqual(date_node["align"], "end")

    def test_concentration_direction_is_white_on_six_advantage_card(self):
        db = self.root / "direction-six.sqlite3"
        _market_db(db, chip=(20.0, 5.0, 0.0))
        with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
            sections = market_data_sections(_event(), db, six_advantage=True)
        chip = next(section for section in sections
                    if "籌碼集中度" in _texts(section))
        header = chip["contents"][0]
        title_group, date_node = header["contents"]
        marker = title_group["contents"][1]
        self.assertEqual(marker["text"], "遽增 🔥")
        self.assertEqual(marker["color"], "#FFFFFF")
        self.assertEqual(title_group["spacing"], "sm")
        self.assertEqual(date_node["text"], "12/04 資料")
        self.assertEqual(_texts(header), ["籌碼集中度", "遽增 🔥", "12/04 資料"])

    def test_invalid_missing_or_nonmonotonic_concentration_has_no_direction(self):
        cases = (
            (5.0, 5.0, 1.0),
            (5.0, 1.0, 3.0),
            (5.0, None, 1.0),
            (1.0, float("inf"), 0.0),
        )
        for index, values in enumerate(cases):
            with self.subTest(values=values):
                db = self.root / f"invalid-direction-{index}.sqlite3"
                _market_db(db, chip=values)
                with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
                    sections = market_data_sections(_event(), db)
                chip = next(section for section in sections
                            if "籌碼集中度" in _texts(section))
                header = chip["contents"][0]
                self.assertEqual(
                    _texts(header),
                    ["籌碼集中度", "12/04 資料"],
                )
                self.assertEqual(len(header["contents"]), 2)
                title_group, date_node = header["contents"]
                self.assertEqual(title_group["layout"], "horizontal")
                self.assertEqual(title_group["spacing"], "sm")
                self.assertEqual(
                    [node["text"] for node in title_group["contents"]],
                    ["籌碼集中度"],
                )
                self.assertEqual(date_node["text"], "12/04 資料")

    def test_stale_concentration_has_no_direction_or_section(self):
        stale = self.root / "stale-direction.sqlite3"
        _market_db(stale, chip_day="2026-12-03", chip=(20.0, 5.0, 0.0))
        with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
            sections = market_data_sections(_event(), stale)
        self.assertFalse(any("籌碼集中度" in _texts(section) for section in sections))

    def test_christmas_long_weekend_keeps_latest_chip(self):
        event = dict(_event(), date="2026-12-28")
        _taiex_store(self.taiex, covered="2026-12-24", rows=("2026-12-24",))
        for day, expected in (("2026-12-24", True), ("2026-12-23", False)):
            db = self.root / (day + ".sqlite3")
            _market_db(db, chip_day=day)
            with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
                lines = market_data_lines(event, db)
            self.assertEqual(any("籌碼集中度" in value for value in lines), expected)

    def test_missing_real_trading_day_still_suppresses_chip(self):
        event = dict(_event(), date="2026-12-28")
        _taiex_store(self.taiex, covered="2026-12-23", rows=("2026-12-23",))
        db = self.root / "missing-session.sqlite3"
        _market_db(db, chip_day="2026-12-23")
        with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
            lines = market_data_lines(event, db)
        self.assertFalse(any("籌碼集中度" in value for value in lines))


    def test_official_2027_closures_keep_latest_chip_on_full_cards(self):
        # Prior completed session and the first session after each holiday block.
        cases = (
            ("2026-12-31", "2027-01-04"),
            ("2027-02-01", "2027-02-11"),
            ("2027-02-26", "2027-03-02"),
            ("2027-04-02", "2027-04-07"),
            ("2027-04-29", "2027-05-03"),
            ("2027-06-08", "2027-06-10"),
            ("2027-09-14", "2027-09-16"),
            ("2027-09-27", "2027-09-29"),
            ("2027-10-08", "2027-10-12"),
            ("2027-10-22", "2027-10-26"),
            ("2027-12-23", "2027-12-27"),
            ("2027-12-30", "2028-01-03"),
        )
        for previous, signal_day in cases:
            db = self.root / (previous + ".sqlite3")
            _market_db(db, chip_day=previous)
            _taiex_store(self.taiex, covered=previous, rows=(previous,))
            with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}), \
                 patch("twse_session_gate_v1.fetch_schedule", side_effect=AssertionError("network")), \
                 patch("urllib.request.urlopen", side_effect=AssertionError("network")):
                for grade in ("P1", "A", "B", "C"):
                    with self.subTest(signal_day=signal_day, grade=grade):
                        event = dict(_event(), date=signal_day, signal_class=grade)
                        final = add_market_data_to_flex(build_flex(event), event, db)
                        rendered = _texts(final)
                        self.assertIn("籌碼集中度", rendered)
                        self.assertIn(previous[5:].replace("-", "/") + " 資料", rendered)
                        for value in ("1日", "-7.74%", "3日", "+3.70%", "5日", "+5.50%"):
                            self.assertIn(value, rendered)
                        self.assertIn("10月營收", rendered)

    def test_2027_missing_session_or_unsupported_weekday_still_hides_chip(self):
        cases = (
            ("2026-12-30", "2027-01-04"),  # Dec 31 trading missing
            ("2027-02-01", "2027-02-12"),  # Feb 11 trading missing
            ("2027-12-30", "2028-01-04"),  # unsupported 2028 weekday
        )
        for previous, signal_day in cases:
            with self.subTest(signal_day=signal_day):
                db = self.root / ("missing-" + signal_day + ".sqlite3")
                _market_db(db, chip_day=previous)
                _taiex_store(self.taiex, covered=previous, rows=(previous,))
                event = dict(_event(), date=signal_day)
                with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
                    final = add_market_data_to_flex(build_flex(event), event, db)
                self.assertNotIn("籌碼集中度", _texts(final))
                self.assertIn("10月營收", _texts(final))

    def test_new_year_rejects_stale_chip_even_with_current_taiex(self):
        event = dict(_event(), date="2027-01-04")
        _taiex_store(self.taiex, covered="2026-12-31", rows=("2026-12-31",))
        db = self.root / "stale-new-year.sqlite3"
        _market_db(db, chip_day="2026-12-30")
        with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
            final = add_market_data_to_flex(build_flex(event), event, db)
        self.assertNotIn("籌碼集中度", _texts(final))
        self.assertIn("10月營收", _texts(final))

    def test_stale_chip_is_omitted_but_revenue_is_retained(self):
        stale = self.root / "stale.sqlite3"
        _market_db(stale, chip_day="2026-12-03")
        with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
            lines = market_data_lines(_event(), stale)
        self.assertFalse(any("籌碼集中度" in value for value in lines))
        self.assertTrue(any("10月營收" in value for value in lines))

    def test_missing_or_stale_taiex_coverage_suppresses_chip(self):
        stale_store = self.root / "stale-taiex.json"
        _taiex_store(stale_store, covered="2026-12-03")
        with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(stale_store)}):
            self.assertFalse(any("籌碼集中度" in value
                                 for value in market_data_lines(_event(), self.db)))

    def test_nulls_do_not_render_as_zero_or_blank_high_lines(self):
        null_db = self.root / "null.sqlite3"
        _market_db(null_db, chip=(None, None, None), yoy=None, mom=0,
                   months_high=None, high_since=None)
        with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
            lines = market_data_lines(_event(), null_db)
        self.assertFalse(any("籌碼集中度" in value for value in lines))
        self.assertFalse(any("新高" in value for value in lines))
        self.assertFalse(any("YoY" in value for value in lines))
        self.assertIn("+0.00%", lines)
        self.assertFalse(any(value == "" for value in lines))

    def test_revenue_period_rolls_forward_and_future_observation_is_hidden(self):
        changed = self.root / "november.sqlite3"
        _market_db(changed, period="2026-11", first_seen="2026-12-06",
                   updated="2026-12-07", months_high=None, high_since=None)
        with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
            lines = market_data_lines(_event(), changed)
        self.assertIn("11月營收", lines)
        self.assertIn("12/06 取得", lines)
        self.assertFalse(any("🔥" in value or "2013年以來" in value for value in lines))
        future = self.root / "future.sqlite3"
        _market_db(future, first_seen="2026-12-08", updated="2026-12-08")
        with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
            self.assertFalse(any("營收" in value for value in market_data_lines(_event(), future)))

    def test_three_card_palettes_keep_added_sections_readable_and_action_order(self):
        base = build_flex(_event())
        styles = (None, "core", "six_advantage")
        for hint in styles:
            indicators = {
                "osc": 0.08, "osc_delta": 0.01, "weekly_kd": "golden_cross",
                "ma_cross_day": 1, "ma20_first_above": True,
                "quality": {"status": "EVALUATED", "hint": hint},
            }
            styled = enrich_preview(base, indicators)
            with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
                final = add_market_data_to_flex(styled, _event(), self.db)
            texts = _texts(final)
            self.assertLess(texts.index("20MA✦ 今日站上"), texts.index("籌碼集中度"))
            self.assertLess(texts.index("12/04 資料"), texts.index("量化辨識"))
            bubble_bytes = len(json.dumps(
                final["contents"], ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8"))
            self.assertLess(bubble_bytes, 30 * 1024)
            self.assertTrue(all(value in texts for value in _texts(base)))
            white_panels = [
                node for node in _walk(final)
                if node.get("type") == "box" and node.get("backgroundColor") == "#FFFFFF"
                and "籌碼集中度" in _texts(node)
            ]
            if hint != "core":
                self.assertFalse(white_panels)
            else:
                self.assertTrue(white_panels)  # existing split-card lower half stays white
            if hint == "six_advantage":
                self.assertEqual(final["contents"]["body"]["backgroundColor"], "#801B2B")

    def test_chip_revenue_columns_and_separators_match_card_palette(self):
        for hint, expected_separator in ((None, "#ECEDEF"), ("core", "#ECEDEF"),
                                         ("six_advantage", "#A95561")):
            with self.subTest(hint=hint):
                with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
                    sections = market_data_sections(
                        _event(), self.db, six_advantage=(hint == "six_advantage"))
                chip = next(section for section in sections
                            if "籌碼集中度" in _texts(section))
                revenue = next(section for section in sections
                                if "10月營收" in _texts(section))
                self.assertEqual(chip["margin"], "sm")
                self.assertEqual(revenue["margin"], "lg")
                chip_row = chip["contents"][1]
                self.assertEqual(chip_row["spacing"], "xs")
                self.assertEqual([cell["flex"] for cell in chip_row["contents"]], [1, 1, 1])
                revenue_row = next(
                    node for node in _walk(revenue)
                    if node.get("type") == "box" and node.get("layout") == "horizontal"
                    and any("YoY" in _texts(cell) or "MoM" in _texts(cell)
                            for cell in node.get("contents", []))
                )
                self.assertEqual(revenue_row["spacing"], "xs")
                self.assertEqual(len(revenue_row["contents"]), 3)
                self.assertEqual([cell["flex"] for cell in revenue_row["contents"]], [1, 1, 1])
                self.assertEqual(_texts(revenue_row["contents"][0])[:1], ["YoY"])
                self.assertEqual(_texts(revenue_row["contents"][1])[:1], ["MoM"])
                self.assertEqual(revenue_row["contents"][2]["contents"][0]["type"], "filler")

                styled = enrich_preview(build_flex(_event()), {
                    "osc": 0.08, "osc_delta": 0.01,
                    "quality": {"status": "EVALUATED", "hint": hint},
                })
                with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(self.taiex)}):
                    final = add_market_data_to_flex(styled, _event(), self.db)
                def find_chip_predecessor(node):
                    if isinstance(node, dict):
                        children = node.get("contents")
                        if isinstance(children, list):
                            for index, child in enumerate(children):
                                if (child.get("type") == "box"
                                        and child.get("layout") == "vertical"
                                        and child.get("margin") == "sm"
                                        and child.get("contents")
                                        and "籌碼集中度" in _texts(child["contents"][0])):
                                    return children[index - 1] if index else None
                            for child in children:
                                result = find_chip_predecessor(child)
                                if result is not None:
                                    return result
                    elif isinstance(node, list):
                        for child in node:
                            result = find_chip_predecessor(child)
                            if result is not None:
                                return result
                    return None
                divider = find_chip_predecessor(final["contents"]["body"])
                self.assertEqual(divider, {
                    "type": "separator", "color": expected_separator, "margin": "lg",
                })

    def test_missing_db_keeps_original_flex_exactly(self):
        base = build_flex(_event())
        missing = self.root / "missing.sqlite3"
        self.assertEqual(add_market_data_to_flex(base, _event(), missing), base)


class CoverageSummaryTests(TestCase):
    def test_null_concentration_cells_are_missing_not_zero(self):
        rows = [
            {"concentration_1d": 0.0, "concentration_3d": -1.0,
             "concentration_5d": 2.0},
            {"concentration_1d": None, "concentration_3d": 0.0,
             "concentration_5d": None},
        ]
        self.assertEqual(coverage_summary(rows, 2), {
            "symbols": 2,
            "valid": {"concentration_1d": 1, "concentration_3d": 2,
                      "concentration_5d": 1},
            "missing": {"concentration_1d": 1, "concentration_3d": 0,
                        "concentration_5d": 1},
            "complete": 1,
        })


class MaintenanceFlexTests(TestCase):
    def test_white_navy_report_counts_date_distribution_and_time(self):
        card = build_maintenance_flex(
            "2026-12-07", "已更新",
            {"trade_date": "2026-12-04", "f10_coverage": {
                "symbols": 1447, "complete": 1435,
                "valid": {"concentration_1d": 1435, "concentration_3d": 1435,
                          "concentration_5d": 1435}}},
            "已更新", {"symbols": 1447, "updated": 1444, "pending": 3,
                       "period_counts": {"2026-10": 1444}, "new_period_count": 25},
            completed_at="21:08",
        )
        texts = _texts(card)
        self.assertEqual(card["contents"]["header"]["backgroundColor"], "#193B63")
        self.assertEqual(card["contents"]["body"]["backgroundColor"], "#FFFFFF")
        for expected in ("籌碼與基本面資料維護", "2026-12-04", "21:08",
                         "目標股票", "有效資料", "缺值股票", "99.17%",
                         "10月營收", "1,444 檔", "今日新增月份", "25 檔",
                         "✓ 資料維護完成", "部分股票缺值・不影響原有辨識流程"):
            self.assertTrue(any(expected in value for value in texts), expected)
        bubble_bytes = len(json.dumps(
            card["contents"], ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8"))
        self.assertLess(bubble_bytes, 30 * 1024)

    def test_holiday_keeps_revenue_and_reports_chip_closed(self):
        card = build_maintenance_flex(
            "2026-12-06", "休市・無須更新", None, "已更新",
            {"symbols": 10, "updated": 10, "period_counts": {"2026-10": 10},
             "new_period_count": 0}, completed_at="21:01", target_count=10,
        )
        self.assertIn("休市・無須更新", "\n".join(_texts(card)))
        self.assertIn("10月營收", _texts(card))
        self.assertIn("10 檔", _texts(card))

    def test_failed_module_shows_safe_reason_and_old_date(self):
        card = build_maintenance_flex(
            "2026-12-07", "更新失敗", None, "已更新", {"symbols": 2, "updated": 2},
            completed_at="21:30", chip_error="artifact_invalid",
            chip_last_valid_date="2026-12-04", chip_old_data_retained=True,
            target_count=2,
        )
        content = "\n".join(_texts(card))
        self.assertIn("artifact_invalid", content)
        self.assertIn("2026-12-04", content)
        self.assertIn("保留舊資料：是", content)
        self.assertNotIn("token", content.lower())


class RevenueSummaryTests(TestCase):
    def test_period_counts_new_months_and_same_month_correction(self):
        temp = __import__("tempfile").TemporaryDirectory(prefix="revenue-summary-")
        self.addCleanup(temp.cleanup)
        db = Path(temp.name) / "revenue.sqlite3"
        with sqlite3.connect(db):
            pass
        first = _revenue_package("2026-12-06", [
            _revenue_row("2330", "2026-10", "2026-12-06", 100.0, "2026-12-05"),
            _revenue_row("2317", "2026-09", "2026-12-06", 90.0, "2026-12-06"),
        ])
        initial = sync_revenue_latest(db, first, "2026-12-06", ["2330", "2317"])
        self.assertEqual(initial["new_period_count"], 1)
        second = _revenue_package("2026-12-07", [
            _revenue_row("2330", "2026-10", "2026-12-07", 101.0, "2026-12-05"),
            _revenue_row("2317", "2026-10", "2026-12-07", 95.0, "2026-12-07"),
        ])
        result = sync_revenue_latest(db, second, "2026-12-07", ["2330", "2317"])
        self.assertEqual(result["period_counts"], {"2026-10": 2})
        self.assertEqual(result["new_period_count"], 1)
        with sqlite3.connect(db) as conn:
            first_seen = conn.execute(
                "SELECT first_observed_date FROM stock_month_revenue_latest WHERE stock_id='2330'"
            ).fetchone()[0]
        self.assertEqual(first_seen, "2026-12-05")


class MaintenanceRetryTests(TestCase):
    def test_bounded_wait_for_actions_artifact_and_single_combined_report(self):
        self.assertEqual(MAX_ATTEMPTS, 7)
        self.assertEqual(RETRY_SECONDS, 300)
        temp = __import__("tempfile").TemporaryDirectory(prefix="maintenance-retry-")
        self.addCleanup(temp.cleanup)
        state_path = Path(temp.name) / "state.json"
        calls = {"chip": 0, "revenue": 0, "send": 0}
        def chip():
            calls["chip"] += 1
            return {"trade_date": "2026-12-04", "f10_coverage": {
                "symbols": 1, "complete": 1,
                "valid": {"concentration_1d": 1, "concentration_3d": 1,
                          "concentration_5d": 1}}}
        def revenue():
            calls["revenue"] += 1
            if calls["revenue"] < MAX_ATTEMPTS:
                raise TimeoutError()
            return {"symbols": 1, "updated": 1,
                    "period_counts": {"2026-10": 1}, "new_period_count": 1}
        def sender(card):
            calls["send"] += 1
            self.assertIn("21:30", "\n".join(_texts(card)))
            return True
        result = None
        for attempt in range(MAX_ATTEMPTS):
            minute = attempt * 5
            now = datetime(2026, 12, 7, 21, minute, tzinfo=ZoneInfo("Asia/Taipei"))
            result = daily_tick(
                now, state_path=state_path, is_trading_day=lambda day: True,
                chip_update=chip, revenue_update=revenue, sender=sender,
                clock=lambda attempt=attempt: attempt * RETRY_SECONDS,
                last_valid_reader=lambda module: "2026-12-04",
                target_count=1,
            )
        self.assertEqual(result, "reported")
        self.assertEqual(calls, {"chip": 1, "revenue": MAX_ATTEMPTS, "send": 1})
        self.assertEqual(json.loads(state_path.read_text())["report_status"], "sent")

    def test_holiday_skips_chip_but_runs_revenue_and_sends(self):
        temp = __import__("tempfile").TemporaryDirectory(prefix="maintenance-holiday-")
        self.addCleanup(temp.cleanup)
        calls = {"chip": 0, "revenue": 0, "send": 0}
        state_path = Path(temp.name) / "state.json"
        result = daily_tick(
            datetime(2026, 12, 6, 21, 0, tzinfo=ZoneInfo("Asia/Taipei")),
            state_path=state_path, is_trading_day=lambda day: False,
            chip_update=lambda: calls.update(chip=calls["chip"] + 1),
            revenue_update=lambda: (calls.update(revenue=calls["revenue"] + 1)
                                    or {"symbols": 1, "updated": 1}),
            sender=lambda card: (calls.update(send=calls["send"] + 1) or True),
            target_count=1,
        )
        self.assertEqual(result, "reported")
        self.assertEqual(calls, {"chip": 0, "revenue": 1, "send": 1})
        state = json.loads(state_path.read_text())
        self.assertEqual(state["modules"]["chip"]["status"], "closed")
        self.assertEqual(state["modules"]["revenue"]["status"], "done")


if __name__ == "__main__":
    main()
    def test_friday_close_is_current_for_monday_after_weekend(self):
        weekend_cursor = self.root / "friday-cursor.json"
        _taiex_store(weekend_cursor, covered="2026-12-04")
        with patch.dict(os.environ, {"TAIEX_HISTORY_PATH": str(weekend_cursor)}):
            lines = market_data_lines(_event(), self.db)
        self.assertTrue(any("12/04" in value for value in lines))

