import csv
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from research.quality_mature_d5_comparison_v1 import (
    _connect_readonly, _group_stats, _pressure_class, _summarize, run,
)


class QualityMatureD5ComparisonV1Tests(unittest.TestCase):
    def test_pressure_group_uses_longest_not_above_and_unknown_precedence(self):
        self.assertEqual(_pressure_class({"price_vs_ma100": "ABOVE", "price_vs_ma20": "BELOW",
                                          "price_vs_ma10": "ABOVE", "price_vs_ma5": "ABOVE"}),
                         "20MA_PRESSURE")
        self.assertEqual(_pressure_class({"price_vs_ma100": "EQUAL", "price_vs_ma20": "ABOVE",
                                          "price_vs_ma10": "ABOVE", "price_vs_ma5": "ABOVE"}),
                         "100MA_PRESSURE")
        self.assertEqual(_pressure_class({"price_vs_ma100": "UNKNOWN", "price_vs_ma20": "BELOW",
                                          "price_vs_ma10": "BELOW", "price_vs_ma5": "BELOW"}),
                         "UNKNOWN")
        self.assertEqual(_pressure_class({"price_vs_ma100": "ABOVE", "price_vs_ma20": "ABOVE",
                                          "price_vs_ma10": "ABOVE", "price_vs_ma5": "ABOVE"}),
                         "NO_MA_PRESSURE")

    def test_statistics_show_effective_denominators_and_unknown_censored(self):
        rows = [
            {"hit_10pct_d3_status": "HIT", "hit_10pct_d3_days_after_signal": "1",
             "hit_20pct_d5_status": "HIT", "hit_20pct_d5_days_after_signal": "2",
             "d5_full_mae_pct": -7, "d5_fell_5pct": True, "d5_fell_10pct": False,
             "d5_close_return_pct": 8},
            {"hit_10pct_d3_status": "NOT_HIT", "hit_20pct_d5_status": "NOT_HIT",
             "d5_full_mae_pct": -2, "d5_fell_5pct": False, "d5_fell_10pct": False,
             "d5_close_return_pct": 2},
            {"hit_10pct_d3_status": "CENSORED", "hit_20pct_d5_status": "UNKNOWN",
             "d5_full_mae_pct": -1, "d5_fell_5pct": False, "d5_fell_10pct": False,
             "d5_close_return_pct": 1},
        ]
        result = _summarize(rows)
        self.assertEqual(result["n_signals"], 3)
        self.assertEqual(result["d3_10pct_valid_n"], 2)
        self.assertEqual(result["d3_10pct_unknown_n"], 0)
        self.assertEqual(result["d3_10pct_censored_n"], 1)
        self.assertEqual(result["d5_20pct_valid_n"], 2)
        self.assertEqual(result["d5_20pct_unknown_n"], 1)
        self.assertAlmostEqual(result["d5_full_mae_mean_pct"], -10 / 3)
        self.assertEqual(result["fell_5pct_n"], 1)

    def test_full_period_mae_includes_drawdown_after_early_target_hit_and_maturity_gate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f15_root = root / "f15"
            day_dir = f15_root / "2026-12-01"
            day_dir.mkdir(parents=True)
            db_path = root / "history.sqlite3"
            db = sqlite3.connect(db_path)
            db.execute("CREATE TABLE daily_ohlcv(symbol, day, open, high, low, close)")
            days = ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08"]
            # The preserved outcome says D5 target was hit on D2. Put the
            # -5% low on D3 to verify full-horizon MAE includes post-hit risk.
            daily = [("2330", day, 100, 130, low, close) for day, low, close in zip(
                days, [99, 100, 95, 99, 97], [105, 110, 115, 118, 120])]
            db.executemany("INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?)", daily)
            db.commit()
            db.close()
            f15 = {
                "identity": {"date": "2026-12-01", "stock_id": "2330", "signal_class": "A",
                             "recognition_time": "09:00", "stock_name": "測試"},
                "production_event_snapshot": {"line_sent": True,
                    "line_sent_at_utc": "2026-12-01T01:00:30+00:00"},
                "trajectory_raw_1m": [
                    {"date": "2026-12-01", "minute": "09:00", "open": 100,
                     "high": 101, "low": 99, "close": 100},
                    {"date": "2026-12-01", "minute": "09:01", "open": 100,
                     "high": 112, "low": 98, "close": 110},
                    {"date": "2026-12-01", "minute": "09:02", "open": 110,
                     "high": 115, "low": 100, "close": 112},
                ]}
            (day_dir / "2330_A_0900.json").write_text(json.dumps(f15), encoding="utf-8")
            csv_path = root / "indicator_rebuild.csv"
            fieldnames = ["date", "stock_id", "signal_type", "recognition_time", "entry_price",
                          "entry_minute", "hit_20pct_d5_complete", "hit_20pct_d5_status",
                          "hit_20pct_d5_days_after_signal", "hit_10pct_d3_status",
                          "hit_10pct_d3_days_after_signal", "price_vs_ma5", "price_vs_ma10",
                          "price_vs_ma20", "price_vs_ma100", "osc_sign", "osc_trend",
                          "weekly_kd", "ma_cross_day_1_5"]
            rows = [
                {"date": "2026-12-01", "stock_id": "2330", "signal_type": "A",
                 "recognition_time": "09:00", "entry_price": 100, "entry_minute": "09:01",
                 "hit_20pct_d5_complete": "True", "hit_20pct_d5_status": "HIT",
                 "hit_20pct_d5_days_after_signal": "2", "hit_10pct_d3_status": "HIT",
                 "hit_10pct_d3_days_after_signal": "1", "price_vs_ma5": "ABOVE",
                 "price_vs_ma10": "ABOVE", "price_vs_ma20": "BELOW",
                 "price_vs_ma100": "ABOVE", "osc_sign": "POSITIVE", "osc_trend": "RISING",
                 "weekly_kd": "prepare", "ma_cross_day_1_5": "DAY_1"},
                {"date": "2026-12-01", "stock_id": "2331", "signal_type": "A",
                 "recognition_time": "09:00", "entry_price": 100, "hit_20pct_d5_complete": "False",
                 "hit_20pct_d5_status": "HIT", "hit_10pct_d3_status": "HIT"},
            ]
            with csv_path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(rows)
            calendar_path = root / "taiex_daily.json"
            calendar_path.write_text(json.dumps({"rows": [
                {"date": value, "close": 100} for value in ["2026-12-01", *days]]}), encoding="utf-8")

            with redirect_stdout(io.StringIO()):
                result = run(csv_path, f15_root, db_path, calendar_path,
                             root / "out", expected_count=2)
            self.assertEqual(result["fully_revalidated_included_n"], 1)
            self.assertEqual(result["immature_or_incomplete_excluded_n"], 1)
            self.assertEqual(result["excluded_unknown_reason_counts"], {})
            with (root / "out" / "mature_d5_signals.csv").open(encoding="utf-8-sig", newline="") as handle:
                output = next(csv.DictReader(handle))
            self.assertEqual(output["hit_20pct_d5_status"], "HIT")
            self.assertEqual(output["ma_pressure_group"], "20MA_PRESSURE")
            self.assertAlmostEqual(float(output["d5_full_mae_pct"]), -5.0)
            self.assertEqual(output["d5_fell_5pct"], "True")
            self.assertAlmostEqual(float(output["d5_close_return_pct"]), 20.0)
            self.assertTrue((root / "out" / "mature_d5_summary.csv").is_file())
            read_only = _connect_readonly(db_path)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    read_only.execute(
                        "INSERT INTO daily_ohlcv VALUES('9999','2026-12-09',100,100,100,100)")
            finally:
                read_only.close()


if __name__ == "__main__":
    unittest.main()

