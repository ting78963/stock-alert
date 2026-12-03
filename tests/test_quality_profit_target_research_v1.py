import unittest
import csv
import io
import json
import sqlite3
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

from research.quality_profit_target_research_v1 import (
    BASELINE_TARGET_BY_CLASS, _build_policies, _market_bucket, _net_return,
    _latest_completed_session, _original_market_labels, _session_days_held,
    _summary, _walk_policy,
)


def path(days, candles):
    return {"days": days, "daily": candles}


def candle(op, high, low, close, ma10=100):
    return {"open": op, "high": high, "low": low, "close": close, "ma10": ma10}


class QualityProfitTargetResearchTests(unittest.TestCase):
    def setUp(self):
        self.key = ("2026-11-02", "2330", "A", "10:00")
        self.minutes = [{"open": 100, "high": 100, "low": 99, "close": 100, "minute": "10:01"},
                        {"open": 100, "high": 106, "low": 99, "close": 105, "minute": "10:02"}]

    def test_fixed_targets_and_grade_baseline(self):
        baseline, fixed = _build_policies("B")
        self.assertEqual(BASELINE_TARGET_BY_CLASS, {"P1": 10, "A": 10, "B": 15, "C": 20})
        self.assertEqual(baseline, ("ORIGINAL_GRADE_TARGET", 15))
        self.assertEqual([v for _, v in fixed], [5, 10, 15, 20, 25, 30, None])

    def test_intraday_target_gap_and_holding_day_count(self):
        p = path(["2026-11-02"], {"2026-11-02": candle(100, 107, 99, 104)})
        result = _walk_policy(self.key, "NOT_FOUR", "BULL", "A", 100, p,
                              self.minutes, 5, "FIXED_TP_5", "2026-11-02")
        self.assertEqual(result["exit_reason"], "TARGET_INTRADAY")
        self.assertEqual(result["exit_price"], 105)
        self.assertEqual(result["held_trading_days"], 1)
        self.assertTrue(result["target_day_ohlc_order_unknown"])

    def test_defense_uses_next_session_open_and_no_lookahead(self):
        days = ["2026-11-02", "2026-11-03", "2026-11-04"]
        candles = {
            days[0]: candle(100, 101, 99, 98, ma10=100),
            days[1]: candle(95, 99, 90, 96, ma10=100),
            days[2]: candle(96, 98, 94, 97, ma10=100),
        }
        result = _walk_policy(self.key, "NOT_FOUR", "BEAR", "A", 100,
                              path(days, candles), self.minutes[:1], None,
                              "NO_FIXED_TP", days[-1])
        self.assertEqual(result["exit_reason"], "CLOSE_BELOW_10MA_NEXT_OPEN")
        self.assertEqual(result["exit_date"], days[1])
        self.assertEqual(result["exit_price"], 95)
        self.assertEqual(result["held_trading_days"], 2)

    def test_defense_and_target_gap_same_open_exits_at_open_and_counts_target(self):
        days = ["2026-11-02", "2026-11-03"]
        candles = {days[0]: candle(100, 101, 99, 98, ma10=100),
                   days[1]: candle(106, 108, 104, 107, ma10=100)}
        result = _walk_policy(self.key, "NOT_FOUR", "BEAR", "A", 100,
                              path(days, candles), self.minutes[:1], 5,
                              "FIXED_TP_5", days[-1])
        self.assertEqual(result["exit_price"], 106)
        self.assertEqual(result["exit_reason"], "TARGET_AND_10MA_DEFENSE_GAP_OPEN")
        self.assertTrue(result["target_hit"])

    def test_shared_cutoff_open_positions_are_separate_and_summarized(self):
        days = ["2026-11-02", "2026-11-03"]
        p = path(days, {days[0]: candle(100, 101, 99, 101, ma10=100),
                        days[1]: candle(101, 104, 100, 103, ma10=100)})
        result = _walk_policy(self.key, "SIX", "SIDEWAYS", "C", 100,
                              p, self.minutes[:1], 30, "FIXED_TP_30", days[-1])
        self.assertEqual(result["state"], "OPEN_AT_COMMON_CUTOFF")
        self.assertIsNone(result["realized_net_return_pct"])
        self.assertEqual(result["comparison_return_kind"], "UNREALIZED_MARK")
        stats = _summary([result])
        self.assertEqual(stats["n_open_or_pending"], 1)
        self.assertEqual(stats["closed_realized_net_n"], 0)
        self.assertEqual(stats["target_hit_valid_n"], 1)
        self.assertEqual(stats["target_hit_n"], 0)

    def test_unclassified_market_is_not_guessed(self):
        self.assertEqual(_market_bucket("偏多"), "BULL")
        self.assertEqual(_market_bucket("盤整"), "SIDEWAYS")
        self.assertEqual(_market_bucket("unexpected-label"), "UNKNOWN")

    def test_default_cutoff_excludes_current_taipei_date(self):
        self.assertEqual(_latest_completed_session(
            ["2026-12-01", "2026-12-02", "2026-12-03"], today="2026-12-03"),
            "2026-12-02")

    def test_original_market_labels_use_ordered_source_pairing_without_reclassification(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_path = root / "raw.json"
            py_path = root / "items.py"
            raw_path.write_text(json.dumps({"signals": [
                {"entry_time": "2026-11-02T10:00:00", "stock_id": "2330",
                 "date": "2026-11-02", "signal_class": "A"},
                {"entry_time": "2026-11-03T10:00:00", "stock_id": "2317",
                 "date": "2026-11-03", "signal_class": "B"}]}), encoding="utf-8")
            py_path.write_text(
                "items = ["
                "{'date':'2026-11-02','signal':'A','market':'偏多'},"
                "{'date':'2026-11-03','signal':'B','market':'偏空'}]",
                encoding="utf-8")
            labels = _original_market_labels(raw_path, py_path)
            self.assertEqual(labels[("2026-11-02", "2330", "A")], "偏多")
            self.assertEqual(labels[("2026-11-03", "2317", "B")], "偏空")

    def test_same_day_sell_cost_uses_daytrade_tax_only_for_same_day(self):
        same_day = _net_return(100, 105, True)
        regular = _net_return(100, 105, False)
        self.assertGreater(same_day, regular)
        self.assertEqual(_session_days_held(["d0"], 0), 1)
        self.assertEqual(_session_days_held(["d0", "d1"], 1), 2)

    def test_end_to_end_uses_common_path_for_all_policies_and_preserves_groups(self):
        from research.quality_profit_target_research_v1 import run

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f15_root = root / "f15"
            db_path = root / "history.sqlite3"
            calendar_path = root / "taiex_daily.json"
            input_path = root / "mature.csv"
            out = root / "out"
            days = ["2026-11-02", "2026-11-03", "2026-11-04"]
            all_days = ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22",
                        "2026-10-23", "2026-10-26", "2026-10-27", "2026-10-28",
                        "2026-10-29", "2026-10-30", *days]
            calendar_path.write_text(json.dumps({"rows": [{"date": d, "close": 100}
                                                         for d in all_days]}), encoding="utf-8")
            db = sqlite3.connect(db_path)
            db.execute("CREATE TABLE daily_ohlcv(symbol, day, open, high, low, close)")
            for symbol in ("2330", "2317", "2308"):
                db.executemany("INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?)",
                               [(symbol, d, 100, 102, 99, 100) for d in all_days])
            db.commit()
            db.close()

            source = []
            specs = [("2330", "A", "PURE_FOUR", "偏多"),
                     ("2317", "B", "NOT_FOUR", "偏空"),
                     ("2308", "C", "SIX", "盤整")]
            for symbol, signal_class, group, regime in specs:
                folder = f15_root / days[0]
                folder.mkdir(parents=True, exist_ok=True)
                record = {
                    "identity": {"date": days[0], "stock_id": symbol,
                                 "signal_class": signal_class, "recognition_time": "10:00",
                                 "stock_name": "fixture"},
                    "production_event_snapshot": {
                        "line_sent": True, "line_sent_at_utc": "2026-11-02T02:00:00+00:00",
                        "stock_name": "fixture"},
                    "trajectory_raw_1m": [{"date": days[0], "minute": "10:01",
                        "open": 100, "high": 102, "low": 99, "close": 101}],
                }
                (folder / f"{symbol}_{signal_class}_1000.json").write_text(
                    json.dumps(record), encoding="utf-8")
                source.append({"date": days[0], "stock_id": symbol,
                               "signal_type": signal_class, "recognition_time": "10:00",
                               "entry_price": "100", "quality_group": group,
                               "market_regime": regime})
            with input_path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(source[0]))
                writer.writeheader()
                writer.writerows(source)

            with redirect_stdout(io.StringIO()):
                result = run(input_path, f15_root, db_path, calendar_path, out,
                             expected_total=3,
                             expected_groups={"NOT_FOUR": 1, "PURE_FOUR": 1,
                                              "SIX": 1, "UNKNOWN": 0})
            self.assertEqual(result["processed_signals_n"], 3)
            self.assertEqual(result["market_regime_bucket_counts"],
                             {"BEAR": 1, "BULL": 1, "SIDEWAYS": 1})
            with (out / "quality_profit_target_v1_trades.csv").open(
                    encoding="utf-8-sig", newline="") as handle:
                trades = list(csv.DictReader(handle))
            self.assertEqual(len(trades), 3 * 8)
            for symbol in ("2330", "2317", "2308"):
                rows = [row for row in trades if row["stock_id"] == symbol]
                self.assertEqual(len(rows), 8)
                self.assertEqual({row["observation_cutoff"] for row in rows}, {days[-1]})
            summary_rows = result["summary"]
            all_bull_fixed_5 = next(row for row in summary_rows
                                    if row["market_regime"] == "BULL"
                                    and row["quality_group"] == "ALL"
                                    and row["policy"] == "FIXED_TP_5")
            self.assertEqual(all_bull_fixed_5["input_cohort_n"], 1)
            self.assertEqual(all_bull_fixed_5["common_path_valid_n"], 1)
            self.assertEqual(all_bull_fixed_5["data_unknown_n"], 0)
            original = sqlite3.connect(db_path)
            try:
                self.assertEqual(original.execute("SELECT COUNT(*) FROM daily_ohlcv").fetchone()[0],
                                 len(all_days) * 3)
            finally:
                original.close()


if __name__ == "__main__":
    unittest.main()
