import csv
import json
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from research.quality_not_four_feature_review_v1 import (
    MFE_POLICY, _connect_readonly, _d5_mfe, _linear_percentile, run,
)


class QualityNotFourFeatureReviewTests(unittest.TestCase):
    def test_linear_percentile_definition(self):
        self.assertEqual(_linear_percentile([1, 2, 3, 4], 0.75), 3.25)
        self.assertEqual(_linear_percentile([1, 2, 3, 4], 0.90), 3.7)
        self.assertIsNone(_linear_percentile([], 0.75))

    def test_d5_mfe_same_entry_and_full_five_session_window_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "history.sqlite3"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE daily_ohlcv(symbol,day,open,high,low,close)")
            days = ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08"]
            highs = [110, 120, 115, 130, 125]
            conn.executemany("INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?)",
                             [("2330", day, 100, high, 95, 105) for day, high in zip(days, highs)])
            conn.commit()
            conn.close()
            record = {
                "production_event_snapshot": {"line_sent": True,
                    "line_sent_at_utc": "2026-12-01T01:00:30+00:00"},
                "trajectory_raw_1m": [
                    {"date": "2026-12-01", "minute": "09:00", "open": 100,
                     "high": 101, "low": 99, "close": 100},
                    {"date": "2026-12-01", "minute": "09:01", "open": 100,
                     "high": 105, "low": 98, "close": 102},
                ],
            }
            conn = _connect_readonly(db_path)
            try:
                mfe, reason = _d5_mfe({"date": "2026-12-01", "stock_id": "2330",
                                      "signal_type": "A", "recognition_time": "09:00",
                                      "entry_price": 100}, record, conn,
                                     ["2026-12-01", *days])
                self.assertIsNone(reason)
                self.assertAlmostEqual(mfe, 30.0)
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("INSERT INTO daily_ohlcv VALUES('9999','2026-12-09',100,100,100,100)")
            finally:
                conn.close()

    def test_only_not_four_feature_rows_and_reference_cohorts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f15_root = root / "f15"
            day = "2026-12-01"
            day_dir = f15_root / day
            day_dir.mkdir(parents=True)
            db_path = root / "db.sqlite3"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE daily_ohlcv(symbol,day,open,high,low,close)")
            future = ["2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08"]
            for symbol in ("1111", "2222", "3333", "4444"):
                conn.executemany("INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?)",
                                 [(symbol, d, 100, 110, 95, 105) for d in future])
            conn.commit()
            conn.close()
            input_rows = []
            for symbol, group, osc, mae in [
                ("1111", "NOT_FOUR", "POSITIVE", -4),
                ("2222", "PURE_FOUR", "NEGATIVE", -3),
                ("3333", "SIX", "POSITIVE", -2),
                ("4444", "UNKNOWN", "UNKNOWN", -8),
            ]:
                input_rows.append({"date": day, "stock_id": symbol, "signal_type": "A",
                    "recognition_time": "09:00", "quality_group": group,
                    "entry_price": 100, "hit_10pct_d3_status": "HIT",
                    "hit_10pct_d3_days_after_signal": "2",
                    "hit_10pct_d3_max_adverse_before_hit_pct": -1,
                    "hit_20pct_d5_status": "NOT_HIT",
                    "hit_20pct_d5_days_after_signal": "",
                    "hit_20pct_d5_max_adverse_before_hit_pct": "",
                    "d5_full_mae_pct": mae, "d5_fell_5pct": False,
                    "d5_fell_10pct": False, "d5_close_return_pct": 3,
                    "price_vs_ma5": "ABOVE", "price_vs_ma10": "BELOW",
                    "price_vs_ma20": "ABOVE", "price_vs_ma100": "ABOVE",
                    "ma_pressure_group": "10MA_PRESSURE", "osc_sign": osc,
                    "osc_trend": "RISING", "weekly_kd": "prepare",
                    "ma_cross_day_1_5": "DAY_1"})
                record = {"identity": {"date": day, "stock_id": symbol,
                    "signal_class": "A", "recognition_time": "09:00"},
                    "production_event_snapshot": {"line_sent": True,
                    "line_sent_at_utc": "2026-12-01T01:00:30+00:00"},
                    "trajectory_raw_1m": [
                        {"date": day, "minute": "09:00", "open": 100,
                         "high": 101, "low": 99, "close": 100},
                        {"date": day, "minute": "09:01", "open": 100,
                         "high": 105, "low": 98, "close": 102}]}
                (day_dir / f"{symbol}_A_0900.json").write_text(json.dumps(record), encoding="utf-8")
            input_csv = root / "mature.csv"
            with input_csv.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(input_rows[0]))
                writer.writeheader()
                writer.writerows(input_rows)
            calendar = root / "calendar.json"
            calendar.write_text(json.dumps({"rows": [{"date": d} for d in [day, *future]]}),
                                encoding="utf-8")
            counts = {"NOT_FOUR": 1, "PURE_FOUR": 1, "SIX": 1, "UNKNOWN": 1}
            result = run(input_csv, f15_root, db_path, calendar, root / "out",
                         expected_total=4, expected_counts=counts)
            summaries = {(r["dimension"], r["category"]): r for r in result["groups"]}
            self.assertEqual(summaries[("reference", "REFERENCE_NOT_FOUR")]["n_signals"], 1)
            self.assertEqual(summaries[("reference", "REFERENCE_PURE_FOUR")]["n_signals"], 1)
            self.assertEqual(summaries[("reference", "REFERENCE_SIX")]["n_signals"], 1)
            self.assertEqual(summaries[("osc_sign", "POSITIVE")]["n_signals"], 1)
            self.assertEqual(summaries[("osc_sign", "NEGATIVE")]["n_signals"], 0)
            self.assertAlmostEqual(summaries[("reference", "REFERENCE_NOT_FOUR")]["d5_mfe_mean_pct"], 10)
            with (root / "out" / "quality_not_four_feature_review_v1_signals.csv").open(
                    encoding="utf-8-sig", newline="") as handle:
                output = list(csv.DictReader(handle))
            self.assertEqual(output[0]["d5_full_mae_pct"], "-4")
            self.assertEqual(output[0]["d5_close_return_pct"], "3")
            self.assertEqual(output[0]["d5_full_mfe_policy"], MFE_POLICY)
            unknown_row = next(r for r in output if r["quality_group"] == "UNKNOWN")
            self.assertEqual(unknown_row["d5_full_mfe_source"], "NOT_ANALYZED_UNKNOWN_QUALITY")


if __name__ == "__main__":
    unittest.main()

