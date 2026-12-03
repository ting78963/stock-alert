import csv
import json
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from research.quality_advantage_mature_d5_v1 import (
    _classify, _load_formal_assessor, run,
)


class QualityAdvantageMatureD5Tests(unittest.TestCase):
    def test_groups_distinguish_pure_four_six_non_four_and_unknown(self):
        self.assertEqual(_classify({"status": "EVALUATED", "core": True,
                                    "six_advantage": True})[0], "SIX")
        self.assertEqual(_classify({"status": "EVALUATED", "core": True,
                                    "six_advantage": False})[0], "PURE_FOUR")
        self.assertEqual(_classify({"status": "EVALUATED", "core": False,
                                    "six_advantage": False})[0], "NOT_FOUR")
        self.assertEqual(_classify({"status": "UNKNOWN", "reason": "short history"})[0], "UNKNOWN")
        self.assertEqual(_classify({"status": "EVALUATED", "core": False,
                                    "six_advantage": True})[0], "UNKNOWN")

    def test_rejects_unpinned_formal_quality_source(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "line_quality_hint_v1.py"
            path.write_text("def assess_quality(*args): return {}\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "FORMAL_QUALITY_SOURCE_MISMATCH"):
                _load_formal_assessor(path)

    def test_mature_sample_join_copies_performance_without_recomputing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            input_csv = root / "mature.csv"
            f15_root = root / "f15"
            day = "2026-12-01"
            day_dir = f15_root / day
            day_dir.mkdir(parents=True)
            db_path = root / "history.sqlite3"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE daily_ohlcv(symbol,day,open,high,low,close)")
            days, current = [], date(2026, 6, 1)
            while len(days) < 125:
                if current.weekday() < 5:
                    days.append(current.isoformat())
                current += timedelta(days=1)
            for symbol in ("1111", "2222", "3333", "4444"):
                conn.executemany(
                    "INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?)",
                    [(symbol, d, 100, 102, 99, 100) for d in days if d < day],
                )
            conn.commit()
            conn.close()

            group_by_symbol = {"1111": "PURE_FOUR", "2222": "SIX",
                               "3333": "NOT_FOUR", "4444": "UNKNOWN"}
            for symbol in group_by_symbol:
                record = {
                    "identity": {"date": day, "stock_id": symbol,
                                 "signal_class": "A", "recognition_time": "10:00"},
                    "production_event_snapshot": {"line_sent": True},
                    "trajectory_raw_1m": [{"date": day, "minute": "10:00",
                                            "close": 101, "marker": symbol}],
                }
                (day_dir / f"{symbol}_A_1000.json").write_text(
                    json.dumps(record), encoding="utf-8")

            fields = ["date", "stock_id", "signal_type", "recognition_time",
                      "hit_10pct_d3_status", "hit_10pct_d3_days_after_signal",
                      "hit_20pct_d5_status", "hit_20pct_d5_days_after_signal",
                      "d5_full_mae_pct", "d5_fell_5pct", "d5_fell_10pct",
                      "d5_close_return_pct"]
            statuses = [("HIT", "1", "HIT", "3"),
                        ("NOT_HIT", "", "HIT", "4"),
                        ("CENSORED", "", "NOT_HIT", ""),
                        ("UNKNOWN", "", "UNKNOWN", "")]
            source = []
            for idx, (symbol, outcomes) in enumerate(zip(group_by_symbol, statuses)):
                source.append({"date": day, "stock_id": symbol, "signal_type": "A",
                               "recognition_time": "10:00",
                               "hit_10pct_d3_status": outcomes[0],
                               "hit_10pct_d3_days_after_signal": outcomes[1],
                               "hit_20pct_d5_status": outcomes[2],
                               "hit_20pct_d5_days_after_signal": outcomes[3],
                               "d5_full_mae_pct": [-6, -3, -1, -8][idx],
                               "d5_fell_5pct": [True, False, False, True][idx],
                               "d5_fell_10pct": False,
                               "d5_close_return_pct": [7, 4, -2, -5][idx]})
            with input_csv.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()
                writer.writerows(source)

            calls = []
            def fake_assess(history, minutes, signal_day, recognition):
                calls.append((len(history), max(r["date"] for r in history), signal_day, recognition))
                marker = minutes[0]["marker"]
                if marker == "4444":
                    return {"status": "UNKNOWN", "reason": "daily_history_lt_101"}
                return {"status": "EVALUATED", "core": marker in {"1111", "2222"},
                        "six_advantage": marker == "2222",
                        "inputs": {"recognition_price": 101}}

            result = run(input_csv, f15_root, db_path, root / "unused.py",
                         root / "out", expected_count=4, assessor=fake_assess)
            groups = {row["group"]: row for row in result["groups"]}
            self.assertEqual(groups["ALL"]["n_signals"], 4)
            self.assertEqual(groups["FOUR_CORE_INCLUDING_SIX"]["n_signals"], 2)
            self.assertEqual(groups["PURE_FOUR_EXCLUDING_SIX"]["n_signals"], 1)
            self.assertEqual(groups["SIX"]["n_signals"], 1)
            self.assertEqual(groups["NOT_FOUR_EVALUATED_ONLY"]["n_signals"], 1)
            self.assertEqual(groups["UNKNOWN"]["n_signals"], 1)
            self.assertEqual(len(calls), 4)
            self.assertTrue(all(call[1] < day and call[3] == "10:00" for call in calls))
            with (root / "out" / "quality_advantage_mature_d5_signals.csv").open(
                    encoding="utf-8-sig", newline="") as handle:
                output = list(csv.DictReader(handle))
            self.assertEqual(output[0]["d5_close_return_pct"], "7")
            self.assertEqual(output[3]["quality_group"], "UNKNOWN")


if __name__ == "__main__":
    unittest.main()

