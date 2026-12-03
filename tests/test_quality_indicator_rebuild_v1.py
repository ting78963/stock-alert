import csv
import json
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from research.quality_indicator_rebuild_v1 import (
    _key, _normalize_minute_rows, _outcome_summary, _rebuild_features,
    _statistics, _unknown, run,
)


def _history(count=180, signal_day="2026-12-01"):
    dates = []
    current = date.fromisoformat(signal_day)
    while len(dates) < count:
        current -= timedelta(days=1)
        if current.weekday() < 5:
            dates.append(current.isoformat())
    dates.reverse()
    return [
        {"date": day, "open": 80 + i * 0.1, "high": 82 + i * 0.1,
         "low": 79 + i * 0.1, "close": 81 + i * 0.1}
        for i, day in enumerate(dates)
    ]


def _helpers(root):
    from research.quality_indicator_rebuild_v1 import _load_helpers
    return _load_helpers(root)


class QualityIndicatorRebuildV1Tests(unittest.TestCase):
    def test_minute_time_normalizer_accepts_hhmm_seconds_and_mixed_rows(self):
        original = [
            {"minute": "09:00", "close": 1},
            {"minute": "09:01:00", "close": 2},
            {"minute": "09:02", "close": 3},
        ]
        normalized = _normalize_minute_rows(original)
        self.assertEqual([row["minute"] for row in normalized],
                         ["09:00:00", "09:01:00", "09:02:00"])
        self.assertEqual([row["minute"] for row in original],
                         ["09:00", "09:01:00", "09:02"])

    def test_rebuild_normalizes_both_t0_and_pre_t0_without_osc_lookahead(self):
        root = Path(__file__).resolve().parents[1]
        history = _history()
        base = {"identity": {"date": "2026-12-01", "stock_id": "2330",
                              "signal_class": "A", "recognition_time": "10:00"},
                "causal_anchor": {"recognition_price": 101.0},
                "trajectory_raw_1m": [
                    {"date": "2026-12-01", "minute": "09:59:00", "open": 99,
                     "high": 101, "low": 98, "close": 100},
                    {"date": "2026-12-01", "minute": "10:00", "open": 100,
                     "high": 102, "low": 99, "close": 101},
                    {"date": "2026-12-01", "minute": "10:01:00", "open": 102,
                     "high": 104, "low": 101, "close": 103},
                ]}
        result = _rebuild_features(base, history, _helpers(root))
        self.assertEqual(result["rebuild_status"], "EVALUATED")
        self.assertIsNotNone(result["osc"])
        self.assertEqual([row["minute"] for row in base["trajectory_raw_1m"]],
                         ["09:59:00", "10:00", "10:01:00"])

        changed_t0 = json.loads(json.dumps(base))
        changed_t0["trajectory_raw_1m"][1]["close"] = 200
        changed_t0["trajectory_raw_1m"][1]["high"] = 200
        changed_t0["causal_anchor"]["recognition_price"] = 200
        changed_result = _rebuild_features(changed_t0, history, _helpers(root))
        self.assertEqual(result["osc"], changed_result["osc"])
        self.assertEqual(result["osc_delta"], changed_result["osc_delta"])

    def test_identity_key_uses_existing_outcome_csv_fields(self):
        self.assertEqual(_key({"date": "2026-12-01", "stock_id": "2330",
                               "signal_type": "A", "recognition_time": "10:15:00"}),
                         ("2026-12-01", "2330", "A", "10:15"))

    def test_rebuild_uses_prior_daily_rows_and_t0_minute_only(self):
        root = Path(__file__).resolve().parents[1]
        history = _history()
        record = {"identity": {"date": "2026-12-01", "stock_id": "2330",
                               "signal_class": "A", "recognition_time": "10:00"},
                  "causal_anchor": {"recognition_price": 101.0},
                  "trajectory_raw_1m": [
                      {"date": "2026-12-01", "minute": "09:59", "open": 100,
                       "high": 101, "low": 99, "close": 100},
                      {"date": "2026-12-01", "minute": "10:00", "open": 100,
                       "high": 102, "low": 99, "close": 101},
                      {"date": "2026-12-01", "minute": "10:01", "open": 500,
                       "high": 900, "low": 1, "close": 700},
                  ]}
        helpers = _helpers(root)
        first = _rebuild_features(record, history, helpers)
        changed_after = json.loads(json.dumps(record))
        changed_after["trajectory_raw_1m"][-1]["close"] = 1.0
        second = _rebuild_features(changed_after, history, helpers)
        self.assertEqual(first, second)
        self.assertEqual(first["recognition_price"], 101.0)
        self.assertAlmostEqual(first["ma5"], sum([history[-4+i]["close"] for i in range(4)] + [101.0]) / 5)
        self.assertIn(first["price_vs_ma5"], {"ABOVE", "BELOW", "EQUAL"})
        self.assertIn(first["osc_sign"], {"POSITIVE", "NEGATIVE", "ZERO", "UNKNOWN"})
        self.assertIn(first["osc_trend"], {"RISING", "FALLING", "FLAT", "UNKNOWN"})
        self.assertIn(first["ma_cross_day_1_5"], {"DAY_1", "DAY_2", "DAY_3", "DAY_4",
                                                    "DAY_5", "NO_CROSS_1_TO_5", "UNKNOWN"})

    def test_future_daily_history_is_rejected(self):
        history = _history()
        history[-1]["date"] = "2026-12-01"
        record = {"identity": {"date": "2026-12-01", "recognition_time": "09:00"},
                  "trajectory_raw_1m": [{"minute": "09:00", "close": 100}]}
        result = _rebuild_features(record, history, _helpers(Path(__file__).resolve().parents[1]))
        self.assertEqual(result["rebuild_status"], "UNKNOWN")
        self.assertEqual(result["rebuild_reason"], "DAILY_HISTORY_CONTAINS_SIGNAL_DAY_OR_FUTURE")

    def test_outcome_rates_exclude_unknown_and_censored(self):
        rows = [
            {"hit_10pct_d3_status": "HIT", "hit_10pct_d3_max_adverse_before_hit_pct": -2},
            {"hit_10pct_d3_status": "NOT_HIT"},
            {"hit_10pct_d3_status": "CENSORED"},
            {"hit_10pct_d3_status": "UNKNOWN"},
        ]
        result = _outcome_summary(rows, "hit_10pct_d3", "max_adverse_before_hit_pct")
        self.assertEqual((result["hits"], result["n_known"], result["unknown_n"], result["censored_n"]),
                         (1, 2, 1, 1))
        self.assertEqual(result["rate"], 0.5)
        self.assertEqual(result["hit_pre_target_adverse_mean_pct"], -2)

    def test_run_preserves_outcome_columns_and_uses_sqlite_read_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f15_root = root / "f15"
            day_dir = f15_root / "2026-12-01"
            day_dir.mkdir(parents=True)
            db_path = root / "history.sqlite3"
            history = _history()
            db = sqlite3.connect(db_path)
            db.execute("CREATE TABLE daily_ohlcv(symbol, day, open, high, low, close)")
            db.executemany("INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?)", [
                ("2330", row["date"], row["open"], row["high"], row["low"], row["close"])
                for row in history])
            db.commit()
            db.close()
            record = {"identity": {"date": "2026-12-01", "stock_id": "2330",
                                   "stock_name": "測試", "signal_class": "A",
                                   "recognition_time": "10:00"},
                      "causal_anchor": {"recognition_price": 101.0},
                      "production_event_snapshot": {"line_sent": True},
                      "trajectory_raw_1m": [
                          {"date": "2026-12-01", "minute": "09:59", "open": 100,
                           "high": 101, "low": 99, "close": 100},
                          {"date": "2026-12-01", "minute": "10:00", "open": 100,
                           "high": 102, "low": 99, "close": 101},
                          {"date": "2026-12-01", "minute": "10:01", "open": 102,
                           "high": 104, "low": 101, "close": 103}]}
            (day_dir / "2330_A_1000.json").write_text(json.dumps(record), encoding="utf-8")
            source = root / "all_valid_signals.csv"
            with source.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=["date", "stock_id", "signal_type",
                    "recognition_time", "hit_10pct_d3_status", "hit_10pct_d3_hits"])
                writer.writeheader()
                writer.writerow({"date": "2026-12-01", "stock_id": "2330", "signal_type": "A",
                                 "recognition_time": "10:00", "hit_10pct_d3_status": "HIT",
                                 "hit_10pct_d3_hits": "1"})
            output = root / "output"
            result = run(source, f15_root, db_path, output,
                         project_root=Path(__file__).resolve().parents[1], expected_count=1)
            self.assertEqual(result["input_signals"], 1)
            self.assertFalse(result["outcomes_recomputed"])
            self.assertEqual(result["indicator_evaluated"], 1)
            with (output / "indicator_rebuild.csv").open(encoding="utf-8-sig", newline="") as handle:
                row = next(csv.DictReader(handle))
            self.assertEqual(row["hit_10pct_d3_status"], "HIT")
            self.assertEqual(row["hit_10pct_d3_hits"], "1")
            self.assertTrue((output / "indicator_summary.csv").is_file())
            check = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
            check.execute("PRAGMA query_only=ON")
            with self.assertRaises(sqlite3.OperationalError):
                check.execute("INSERT INTO daily_ohlcv VALUES('9999','2026-12-02',1,1,1,1)")
            check.close()


if __name__ == "__main__":
    unittest.main()

