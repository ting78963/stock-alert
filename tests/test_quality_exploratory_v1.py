import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from research.quality_exploratory_v1 import (
    _connect, _entry_bars, _features, _identity, _iter_f15,
    _near_limit_proxy, _read_calendar, _target_path, run,
)


class QualityExploratoryV1Tests(unittest.TestCase):
    def test_identity_uses_f15_trajectory_identity(self):
        self.assertEqual(_identity({"identity": {
            "date": "2026-12-01", "stock_id": "2330", "signal_class": "A",
            "recognition_time": "10:15:00", "stock_name": "台積電"}}),
            ("2026-12-01", "2330", "A", "10:15"))

    def test_entry_is_first_f15_minute_strictly_after_line_sent(self):
        record = {"trajectory_raw_1m": [
            {"minute": "10:14", "open": 99},
            {"minute": "10:15", "open": 100},
            {"minute": "10:16", "open": 101},
        ]}
        entry, bars, error = _entry_bars(record, {
            "line_sent_at_utc": "2026-12-01T02:15:30+00:00"})
        self.assertIsNone(error)
        self.assertEqual(entry, 101)
        self.assertEqual(bars[0]["minute"], "10:16")

    def test_naive_or_missing_line_timestamp_is_unknown(self):
        self.assertEqual(_entry_bars({"trajectory_raw_1m": []}, {})[2],
                         "LINE_SENT_TIME_MISSING_OR_INVALID")
        self.assertEqual(_entry_bars({"trajectory_raw_1m": []},
                         {"line_sent_at": "2026-12-01T10:15:00"})[2],
                         "LINE_SENT_TIME_MISSING_OR_INVALID")

    def test_target_hit_after_entry_has_hit_day_adverse_and_order_flag(self):
        calendar = [f"2026-12-0{i}" for i in range(1, 7)]
        entry_bars = [{"minute": "10:16", "open": 100, "high": 102, "low": 98}]
        daily = [
            {"date": "2026-12-02", "open": 100, "high": 108, "low": 99, "close": 107},
            {"date": "2026-12-03", "open": 107, "high": 111, "low": 110, "close": 110},
            {"date": "2026-12-04", "open": 110, "high": 112, "low": 109, "close": 111},
        ]
        result = _target_path(100, entry_bars, daily, 3, calendar,
                              "2026-12-01", "2026-12-04", .10)
        self.assertEqual(result["status"], "HIT")
        self.assertEqual(result["hit_date"], "2026-12-03")
        self.assertEqual(result["days_after_signal"], 2)
        self.assertAlmostEqual(result["max_adverse_before_hit_pct"], -2)
        self.assertFalse(result["hit_order_uncertain"])

    def test_hit_day_low_is_separate_when_ohlc_order_is_unknown(self):
        calendar = [f"2026-12-0{i}" for i in range(1, 6)]
        daily = [
            {"date": "2026-12-02", "open": 100, "high": 111, "low": 95, "close": 108},
            {"date": "2026-12-03", "open": 108, "high": 109, "low": 106, "close": 108},
            {"date": "2026-12-04", "open": 108, "high": 109, "low": 106, "close": 108},
        ]
        result = _target_path(100, [{"minute": "10:00", "open": 100,
                                     "high": 101, "low": 99}], daily, 3,
                              calendar, "2026-12-01", "2026-12-04", .10)
        self.assertEqual(result["status"], "HIT")
        self.assertTrue(result["hit_order_uncertain"])
        self.assertAlmostEqual(result["trigger_bar_low_pct"], -5)
        self.assertAlmostEqual(result["max_adverse_before_hit_pct"], -1)

    def test_unmatured_horizon_is_censored_not_failure(self):
        result = _target_path(100, [{"minute": "10:00", "open": 100,
                                     "high": 101, "low": 99}], [], 3,
                              ["2026-12-01", "2026-12-02"],
                              "2026-12-01", "2026-12-02", .10)
        self.assertEqual(result["status"], "CENSORED")
        self.assertFalse(result["complete"])

    def test_mature_horizon_missing_stock_bar_is_unknown(self):
        result = _target_path(100, [{"minute": "10:00", "open": 100,
                                     "high": 101, "low": 99}], [], 2,
                              ["2026-12-01", "2026-12-02", "2026-12-03"],
                              "2026-12-01", "2026-12-03", .10)
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "MISSING_STOCK_DAILY_BAR")

    def test_no_hit_returns_window_drawdown_only_after_maturity(self):
        calendar = [f"2026-12-0{i}" for i in range(1, 5)]
        daily = [
            {"date": "2026-12-02", "open": 100, "high": 103, "low": 95, "close": 100},
            {"date": "2026-12-03", "open": 100, "high": 103, "low": 97, "close": 101},
            {"date": "2026-12-04", "open": 101, "high": 104, "low": 98, "close": 102},
        ]
        result = _target_path(100, [{"minute": "10:00", "open": 100,
                                     "high": 102, "low": 99}], daily, 3,
                              calendar, "2026-12-01", "2026-12-04", .10)
        self.assertEqual(result["status"], "NOT_HIT")
        self.assertAlmostEqual(result["max_adverse_window_pct"], -5)
        self.assertIsNone(result["max_adverse_before_hit_pct"])

    def test_two_day_near_limit_is_explicit_95_percent_proxy(self):
        calendar = ["2026-12-01", "2026-12-02"]
        prior = {"date": "2026-11-30", "close": 100}
        daily = [
            {"date": "2026-12-01", "open": 109, "high": 110, "low": 108,
             "close": 109.5},
            {"date": "2026-12-02", "open": 120, "high": 120, "low": 118,
             "close": 120},
        ]
        result = _near_limit_proxy(prior, daily, "2026-12-01", calendar,
                                   "2026-12-02", 100,
                                   [{"minute": "10:00", "low": 99}])
        self.assertEqual(result["status"], "HIT")
        self.assertEqual(result["hit_date"], "2026-12-02")
        self.assertIn("not verified exchange limit price", result["proxy_definition"])
        self.assertAlmostEqual(result["max_adverse_before_proxy_pct"], -1)

    def test_near_limit_is_unknown_when_daily_close_missing(self):
        result = _near_limit_proxy(None, [], "2026-12-01",
                                   ["2026-12-01", "2026-12-02"], "2026-12-02")
        self.assertEqual(result["status"], "UNKNOWN")

    def test_features_use_only_existing_saved_indicator_snapshot(self):
        result = _features({}, {"line_indicator_snapshot_v1": {
            "ma_cross_day": 1, "ma_prepare": True, "osc": .08,
            "osc_delta": .02, "weekly_kd": "golden_cross"}})
        self.assertEqual(result["ma_cross_day"], 1)
        self.assertEqual(result["osc"], .08)
        self.assertEqual(result["weekly_kd"], "golden_cross")
        self.assertIsNone(result["ma100_pressure"])

    def test_f15_stream_excludes_vcp_and_unsent_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            day = root / "2026-12-01"
            day.mkdir()
            base = {"identity": {"date": "2026-12-01", "stock_id": "2330",
                                  "signal_class": "A", "recognition_time": "10:00"},
                    "production_event_snapshot": {"line_sent": True}}
            (day / "a.json").write_text(json.dumps(base), encoding="utf-8")
            (day / "b.json").write_text(json.dumps(base), encoding="utf-8")
            vcp = json.loads(json.dumps(base))
            vcp["identity"]["signal_class"] = "VCP"
            (day / "c.json").write_text(json.dumps(vcp), encoding="utf-8")
            unsent = json.loads(json.dumps(base))
            unsent["identity"]["stock_id"] = "2317"
            unsent["production_event_snapshot"]["line_sent"] = False
            (day / "d.json").write_text(json.dumps(unsent), encoding="utf-8")
            rows = list(_iter_f15(root))
            self.assertEqual(len(rows), 1)
            self.assertEqual(_identity(rows[0])[1], "2330")

    def test_readers_do_not_mutate_database_and_open_sqlite_read_only(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "history.sqlite3"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE daily_ohlcv(symbol, day, open, high, low, close)")
            conn.execute("INSERT INTO daily_ohlcv VALUES('2330','2026-12-01',100,101,99,100)")
            conn.commit()
            conn.close()
            ro = _connect(db)
            with self.assertRaises(sqlite3.OperationalError):
                ro.execute("INSERT INTO daily_ohlcv VALUES('2330','2026-12-02',100,101,99,100)")
            ro.close()

    def test_calendar_reader_deduplicates_and_sorts(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "calendar.json"
            path.write_text(json.dumps({"rows": [
                {"date": "2026-12-02", "close": 2},
                {"date": "2026-12-01", "close": 1},
                {"date": "2026-12-02", "close": 2}]}), encoding="utf-8")
            self.assertEqual(_read_calendar(path), ["2026-12-01", "2026-12-02"])

    def test_read_only_end_to_end_writes_cohorts_and_censors_correctly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f15 = root / "f15"
            day_dir = f15 / "2026-12-01"
            day_dir.mkdir(parents=True)
            db_path = root / "history.sqlite3"
            db = sqlite3.connect(db_path)
            db.execute("CREATE TABLE daily_ohlcv(symbol, day, open, high, low, close)")
            daily_rows = [
                ("2330", "2026-11-30", 99, 101, 98, 100),
                ("2330", "2026-12-01", 100, 102, 99, 100),
                ("2330", "2026-12-02", 100, 105, 98, 104),
                ("2330", "2026-12-03", 105, 111, 105, 110),
                ("2330", "2026-12-04", 110, 115, 109, 114),
                ("2330", "2026-12-05", 114, 118, 113, 117),
                ("2330", "2026-12-06", 117, 119, 116, 118),
            ]
            db.executemany("INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?)", daily_rows)
            db.commit()
            db.close()
            record = {
                "schema": "f15_trajectory_v1",
                "identity": {"date": "2026-12-01", "stock_id": "2330",
                             "stock_name": "台積電", "signal_class": "A",
                             "recognition_time": "10:15"},
                "causal_anchor": {"recognition_gain_pct": 1.0},
                "production_event_snapshot": {
                    "line_sent": True, "line_sent_at_utc": "2026-12-01T02:15:30+00:00",
                    "source": "FLOW", "line_indicator_snapshot_v1": {
                        "ma_cross_day": 1, "ma_prepare": False, "osc": 0.08,
                        "osc_delta": 0.01, "weekly_kd": "golden_cross"}},
                "trajectory_raw_1m": [
                    {"minute": "10:15", "open": 100, "high": 101, "low": 99},
                    {"minute": "10:16", "open": 100, "high": 102, "low": 99},
                ],
            }
            (day_dir / "2330_A_1015.json").write_text(json.dumps(record), encoding="utf-8")
            calendar_path = root / "taiex.json"
            calendar_path.write_text(json.dumps({"rows": [
                {"date": f"2026-12-0{i}", "close": 100 + i} for i in range(1, 7)]}),
                encoding="utf-8")
            out = root / "out"
            result = run(f15, db_path, calendar_path, out)
            self.assertEqual(result["valid_non_vcp_signals"], 1)
            self.assertEqual(result["cohorts"][0]["hit_10pct_d3"]["hits"], 1)
            self.assertEqual(result["cohorts"][0]["hit_20pct_d5"]["known_n"], 1)
            self.assertTrue((out / "all_valid_signals.csv").is_file())
            self.assertTrue((out / "qualifying_signals.csv").is_file())
            check = sqlite3.connect(db_path)
            self.assertEqual(check.execute("SELECT COUNT(*) FROM daily_ohlcv").fetchone()[0],
                             len(daily_rows))
            check.close()


if __name__ == "__main__":
    unittest.main()

