import unittest
import json
import tempfile
from pathlib import Path

from research.quality_rapid_upside_and_market_potential_v1 import (
    EXPECTED_QUALITY,
    _input_paths,
    _feature_statistics,
    _gain_bucket,
    _load_original_market_labels,
    _market_audit,
    _market_bucket,
    _missing_required_inputs,
    _outcome_adverse,
    _path_metrics,
    _study2_summaries,
    _validate_cohort,
)


class RapidUpsideAndMarketPotentialTests(unittest.TestCase):
    def test_actual_persistent_layout_has_no_manifest_requirement(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "stock-alert"
            run = root / "research" / "quality_exploratory_v1" / "20261203T135612Z"
            for relative in (
                "01_signals/all_valid_signals.csv",
                "02_indicators/indicator_rebuild.csv",
                "03_mature/mature_d5_signals.csv",
                "04_quality/quality_advantage_mature_d5_signals.csv",
                "05_profit_targets",
            ):
                path = run / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                if relative.endswith(".csv"):
                    path.write_text("header\\n", encoding="utf-8")
                else:
                    path.mkdir(exist_ok=True)
            helper = root / "quality_profit_target_research_v1.py"
            helper.write_text("", encoding="utf-8")
            paths = _input_paths(root, run, helper)
            self.assertEqual(paths["all_valid"], run / "01_signals/all_valid_signals.csv")
            self.assertEqual(paths["mature_d5"], run / "03_mature/mature_d5_signals.csv")
            self.assertNotIn("run_manifest", paths)
            self.assertNotIn("quality_summary", _missing_required_inputs(paths))

    def test_cohort_identity_counts_and_december_2_cutoff(self):
        all_rows = []
        for i in range(609):
            day = "2026-12-02" if i == 608 else "2026-09-29"
            all_rows.append({"date": day, "stock_id": f"{i:04d}",
                             "signal_type": "A", "recognition_time": "09:00"})
        indicator_rows = [{**row, "rebuild_status": "EVALUATED" if i < 601 else "UNKNOWN"}
                          for i, row in enumerate(all_rows)]
        mature_rows = all_rows[:518]
        groups = (["PURE_FOUR"] * 166 + ["SIX"] * 4 +
                  ["NOT_FOUR"] * 344 + ["UNKNOWN"] * 4)
        quality_rows = [{**row, "quality_group": group}
                        for row, group in zip(mature_rows, groups)]
        evaluated, actual = _validate_cohort(all_rows, indicator_rows, mature_rows, quality_rows)
        self.assertEqual(evaluated, 601)
        self.assertEqual(actual, EXPECTED_QUALITY)
        self.assertEqual(max(row["date"] for row in all_rows), "2026-12-02")
        with self.assertRaisesRegex(RuntimeError, "SIGNAL_DATE_RANGE"):
            _validate_cohort(all_rows, indicator_rows, mature_rows, quality_rows, "2026-12-01")

    def test_600_rows_or_identity_mismatch_stop_instead_of_fabricating_counts(self):
        rows = [{"date": "2026-09-29", "stock_id": f"{i:04d}",
                 "signal_type": "A", "recognition_time": "09:00"}
                for i in range(609)]
        indicators = [{**row, "rebuild_status": "EVALUATED" if i < 601 else "UNKNOWN"}
                      for i, row in enumerate(rows)]
        mature = rows[:518]
        groups = ["PURE_FOUR"] * 166 + ["SIX"] * 4 + ["NOT_FOUR"] * 344 + ["UNKNOWN"] * 4
        quality = [{**row, "quality_group": group} for row, group in zip(mature, groups)]
        with self.assertRaisesRegex(RuntimeError, "ALL_VALID_COUNT"):
            _validate_cohort(rows[:-1], indicators[:-1], mature, quality)
        bad_indicators = [dict(row) for row in indicators]
        bad_indicators[-1]["stock_id"] = "9999"
        with self.assertRaisesRegex(RuntimeError, "INDICATOR_IDENTITY_SET_MISMATCH"):
            _validate_cohort(rows, bad_indicators, mature, quality)

    def test_market_pairing_helper_is_loaded_from_market_helper_argument(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            raw_json = root / "raw.json"
            raw_json.write_text(json.dumps({"records": [{
                "entry_time": "2026-12-02 09:00", "stock_id": "2330",
                "date": "2026-12-02", "signal_class": "A"}]}), encoding="utf-8")
            source_py = root / "class_research_v2.py"
            source_py.write_text("items = [{'date':'2026-12-02','signal':'A','market':'弱勢'}]\\n",
                                 encoding="utf-8")
            helper = Path(__file__).resolve().parents[1] / "research" / "quality_profit_target_research_v1.py"
            labels = _load_original_market_labels(raw_json, source_py, helper)
            self.assertEqual(labels, {("2026-12-02", "2330", "A"): "弱勢"})

    def test_weak_market_is_not_mapped_to_unknown(self):
        self.assertEqual(_market_bucket("弱勢"), "WEAK")
        self.assertEqual(_market_bucket("多頭"), "BULL")
        self.assertEqual(_market_bucket("空頭"), "BEAR")
        self.assertEqual(_market_bucket("未定義標籤"), "UNKNOWN")

    def test_market_audit_separates_missing_pair_from_unknown_source_label(self):
        signals = [
            {"date": "2026-12-01", "stock_id": "2330", "signal_type": "A", "recognition_time": "10:00"},
            {"date": "2026-12-01", "stock_id": "2317", "signal_type": "B", "recognition_time": "10:01"},
            {"date": "2026-12-01", "stock_id": "2303", "signal_type": "C", "recognition_time": "10:02"},
        ]
        labels = {
            ("2026-12-01", "2330", "A"): "弱勢",
            ("2026-12-01", "2317", "B"): "unmapped",
        }
        assigned, _, reasons, counts, previous_counts, previous_reasons, legacy_unknown = _market_audit(signals, labels)
        self.assertEqual(assigned[("2026-12-01", "2330", "A", "10:00")][1], "WEAK")
        self.assertEqual(assigned[("2026-12-01", "2317", "B", "10:01")][2], "UNRECOGNIZED_ORIGINAL_LABEL")
        self.assertEqual(assigned[("2026-12-01", "2303", "C", "10:02")][2], "NO_ORIGINAL_RESEARCH_PAIR")
        self.assertEqual(reasons["NO_ORIGINAL_RESEARCH_PAIR"], 1)
        self.assertEqual(reasons["UNRECOGNIZED_ORIGINAL_LABEL"], 1)
        self.assertEqual(counts["WEAK"], 1)
        self.assertEqual(previous_counts["UNKNOWN"], 3)
        self.assertEqual(previous_reasons["ORIGINAL_LABEL_UNMAPPED_BY_PREVIOUS_BUCKET"], 2)
        self.assertEqual(len(legacy_unknown), 3)

    def test_feature_rates_and_group_composition_use_complete_denominator(self):
        rows = [
            {"status": "HIT", "features": {"market_regime": "BULL"}, "adverse_pct": -1, "hit_days": 2},
            {"status": "HIT", "features": {"market_regime": "BULL"}, "adverse_pct": -2, "hit_days": 3},
            {"status": "NOT_HIT", "features": {"market_regime": "BULL"}, "adverse_pct": -5, "hit_days": None},
            {"status": "CENSORED", "features": {"market_regime": "BULL"}, "adverse_pct": None, "hit_days": None},
        ]
        result = _feature_statistics(rows, "T", "target")
        bull = next(r for r in result if r["feature"] == "market_regime" and r["category"] == "BULL")
        self.assertEqual(bull["complete_n"], 3)
        self.assertEqual(bull["feature_n"], 3)
        self.assertAlmostEqual(bull["feature_success_rate"], 2 / 3)
        self.assertAlmostEqual(bull["feature_pct_of_success_group"], 1.0)
        self.assertAlmostEqual(bull["max_adverse_mean_pct"], -8 / 3)
        self.assertAlmostEqual(bull["hit_days_median"], 2.5)

    def test_d0_d1_adverse_uses_saved_proxy_for_success_and_failure(self):
        self.assertEqual(_outcome_adverse({
            "near_limit_2day_proxy_max_adverse_before_proxy_pct": -3.2
        }, "near_limit_2day_proxy", "NOT_HIT"), -3.2)

    def test_gain_buckets_are_left_inclusive_and_unknown_safe(self):
        self.assertEqual(_gain_bucket(-0.1), "NEGATIVE")
        self.assertEqual(_gain_bucket(0), "0-1%")
        self.assertEqual(_gain_bucket(4.99), "4-5%")
        self.assertEqual(_gain_bucket(9), "9%+")
        self.assertEqual(_gain_bucket(None), "UNKNOWN")

    def test_d0_uses_only_supplied_post_send_minutes_and_marks_intrabar_order_unknown(self):
        minute_bars = [
            {"minute": "10:02", "open": 100, "high": 102, "low": 99, "close": 101},
            {"minute": "10:03", "open": 101, "high": 105, "low": 98, "close": 104},
        ]
        steps = _path_metrics(100, minute_bars, {}, [], 0)
        self.assertAlmostEqual(steps[0]["mfe_pct"], 5)
        self.assertAlmostEqual(steps[0]["adverse_before_peak_pct"], -1)
        self.assertAlmostEqual(steps[0]["peak_bar_low_return_pct"], -2)
        self.assertTrue(steps[0]["peak_bar_order_unknown"])

    def test_horizon_peak_value_does_not_leak_future_highs_backward(self):
        minutes = [{"open": 100, "high": 102, "low": 99, "close": 101}]
        days = {
            "d1": {"open": 101, "high": 105, "low": 100, "close": 104},
            "d2": {"open": 104, "high": 111, "low": 102, "close": 109},
        }
        steps = _path_metrics(100, minutes, days, ["d1", "d2"], 2)
        self.assertEqual(steps[1]["peak_value"], 105)
        self.assertEqual(steps[2]["peak_value"], 111)
        self.assertAlmostEqual(steps[1]["mfe_pct"], 5)
        self.assertAlmostEqual(steps[2]["mfe_pct"], 11)
        self.assertAlmostEqual(steps[1]["new_upside_pct"], 3)
        self.assertAlmostEqual(steps[2]["new_upside_pct"], 6)

    def test_d15_curve_summary_uses_only_common_complete_paths(self):
        def path(symbol, regime, quality, count):
            steps = [{"mfe_pct": float(i), "new_upside_pct": 1.0, "peak_day": i,
                      "adverse_before_peak_pct": -float(i), "close": 100 + i,
                      "peak_value": 100 + i, "peak_bar_order_unknown": False}
                     for i in range(count)]
            return {"identity": ("2026-10-01", symbol, "A", "10:00"),
                    "signal_class": "A", "quality_group": quality,
                    "market_regime": regime, "steps": steps, "entry_price": 100}
        paths = [path("2330", "BULL", "PURE_FOUR", 16),
                 path("2317", "BULL", "NOT_FOUR", 6)]
        all_signals = [
            {"market_regime": "BULL", "signal_class": "A", "quality_group": "PURE_FOUR"},
            {"market_regime": "BULL", "signal_class": "A", "quality_group": "NOT_FOUR"},
        ]
        summary = _study2_summaries(paths, all_signals, "2026-12-02")
        d15 = next(r for r in summary if r["market_regime"] == "BULL" and r["group"] == "ALL" and r["horizon"] == "D15")
        d5 = next(r for r in summary if r["market_regime"] == "BULL" and r["group"] == "ALL" and r["horizon"] == "D5")
        self.assertEqual(d15["mature_valid_n"], 1)
        self.assertEqual(d5["mature_valid_n"], 2)
        self.assertEqual(d15["not_mature_or_invalid_n"], 1)


if __name__ == "__main__":
    unittest.main()

