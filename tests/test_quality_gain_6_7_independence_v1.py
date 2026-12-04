import unittest
import tempfile
from pathlib import Path

from research.quality_gain_6_7_independence_v1 import (
    _date_concentration,
    _gain_bucket,
    _identity,
    _market_assignments,
    _mfe_statistics,
    _read_detail_csv,
    _target_statistics,
)


class GainBucketTests(unittest.TestCase):
    def test_half_open_gain_bins(self):
        self.assertEqual(_gain_bucket(-0.01), "NEGATIVE")
        self.assertEqual(_gain_bucket(0), "0-1%")
        self.assertEqual(_gain_bucket(5.999), "5-6%")
        self.assertEqual(_gain_bucket(6), "6-7%")
        self.assertEqual(_gain_bucket(6.999), "6-7%")
        self.assertEqual(_gain_bucket(7), "7-8%")
        self.assertEqual(_gain_bucket(9), "9%+")
        self.assertEqual(_gain_bucket(""), "UNKNOWN")

    def test_identity_uses_signal_type_alias(self):
        self.assertEqual(_identity({"date": "2026-12-01T00:00", "stock_id": "2330",
                                    "signal_type": "p1", "recognition_time": "10:05:22"}),
                         ("2026-12-01", "2330", "P1", "10:05"))


class TargetStatisticsTests(unittest.TestCase):
    def test_censored_rows_excluded_and_unknown_gain_not_in_other_ranges(self):
        records = {
            "D3": [
                {"date": "2026-10-01", "signal_class": "A", "quality_group": "NOT_FOUR",
                 "market_regime": "BULL", "gain_bucket": "6-7%", "status": "HIT", "adverse_pct": -2, "hit_days": 2},
                {"date": "2026-10-02", "signal_class": "A", "quality_group": "PURE_FOUR",
                 "market_regime": "BULL", "gain_bucket": "6-7%", "status": "CENSORED", "adverse_pct": None, "hit_days": None},
                {"date": "2026-10-03", "signal_class": "B", "quality_group": "SIX",
                 "market_regime": "BEAR", "gain_bucket": "5-6%", "status": "NOT_HIT", "adverse_pct": -5, "hit_days": None},
                {"date": "2026-10-04", "signal_class": "B", "quality_group": "UNKNOWN",
                 "market_regime": "WEAK", "gain_bucket": "UNKNOWN", "status": "HIT", "adverse_pct": -1, "hit_days": 1},
                {"date": "2026-10-05", "signal_class": "C", "quality_group": "NOT_IN_MATURE_QUALITY_COHORT",
                 "market_regime": "WEAK", "gain_bucket": "4-5%", "status": "NOT_HIT", "adverse_pct": -4, "hit_days": None},
            ]
        }
        table, daily = _target_statistics(records)
        overall = next(r for r in table if r["dimension"] == "ALL" and r["stratum"] == "ALL" and r["gain_bucket"] == "6-7%")
        self.assertEqual((overall["input_n"], overall["complete_n"], overall["hit_n"]), (2, 1, 1))
        # Only known, non-6-7 bins are compared; UNKNOWN gain does not contaminate it.
        self.assertEqual((overall["other_gain_ranges_complete_n"], overall["other_gain_ranges_hit_n"]), (2, 0))
        quality_rows = [r for r in table if r["dimension"] == "QUALITY_GROUP"]
        self.assertNotIn("NOT_IN_MATURE_QUALITY_COHORT", {r["stratum"] for r in quality_rows})
        self.assertIn("UNKNOWN", {r["stratum"] for r in quality_rows})
        self.assertTrue(any(r["signal_date"] == "2026-10-01" and r["hit_n"] == 1 for r in daily))


class MfeClassificationTests(unittest.TestCase):
    def test_detail_reader_allows_each_horizon_once_per_signal(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "detail.csv"
            header = "date,stock_id,signal_class,recognition_time,horizon\n"
            rows = "".join(f"2026-10-01,1111,A,10:01,{h}\n" for h in ("D3", "D5", "D10", "D15"))
            path.write_text(header + rows, encoding="utf-8")
            self.assertEqual(len(_read_detail_csv(path)), 4)
            path.write_text(header + rows + "2026-10-01,1111,A,10:01,D3\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "DUPLICATE_MFE_DETAIL_IDENTITY_HORIZON"):
                _read_detail_csv(path)

    def test_authoritative_quality_and_market_groups_override_saved_detail_labels(self):
        detail = [
            {"date": "2026-10-01", "stock_id": "1111", "signal_class": "A", "recognition_time": "10:01",
             "horizon": "D3", "max_favorable_excursion_pct": "12", "peak_day": "2",
             "adverse_before_peak_pct": "-3", "giveback_from_mfe_pct": "2",
             "quality_group": "UNKNOWN", "market_regime": "BEAR"},
            {"date": "2026-10-02", "stock_id": "2222", "signal_class": "B", "recognition_time": "10:02",
             "horizon": "D3", "max_favorable_excursion_pct": "8", "peak_day": "3",
             "adverse_before_peak_pct": "-4", "giveback_from_mfe_pct": "1",
             "quality_group": "UNKNOWN", "market_regime": "BEAR"},
            {"date": "2026-10-03", "stock_id": "3333", "signal_class": "C", "recognition_time": "10:03",
             "horizon": "D3", "max_favorable_excursion_pct": "6", "peak_day": "1",
             "adverse_before_peak_pct": "-2", "giveback_from_mfe_pct": "0",
             "quality_group": "UNKNOWN", "market_regime": "BEAR"},
        ]
        keys = [_identity(r) for r in detail]
        gain = {keys[0]: "6-7%", keys[1]: "5-6%", keys[2]: "4-5%"}
        quality = {keys[0]: "NOT_FOUR", keys[1]: "UNKNOWN"}  # third is outside mature cohort
        market = {k: ("raw", "BULL", "") for k in keys}
        rows = _mfe_statistics(detail, gain, quality, market)
        not_four = next(r for r in rows if r["horizon"] == "D3" and r["dimension"] == "QUALITY_GROUP"
                        and r["stratum"] == "NOT_FOUR" and r["gain_bucket"] == "6-7%")
        self.assertEqual(not_four["n"], 1)
        self.assertEqual(not_four["mfe_mean_pct"], 12)
        unknown = next(r for r in rows if r["horizon"] == "D3" and r["dimension"] == "QUALITY_GROUP"
                       and r["stratum"] == "UNKNOWN" and r["gain_bucket"] == "5-6%")
        self.assertEqual(unknown["n"], 1)
        self.assertNotIn("NOT_IN_MATURE_QUALITY_COHORT", {r["stratum"] for r in rows if r["dimension"] == "QUALITY_GROUP"})

    def test_original_market_pairing_is_loaded_from_helper_argument(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            helper = root / "helper.py"
            helper.write_text(
                "def _original_market_labels(raw_json, source_py):\n"
                "    return {('2026-10-01', '1111', 'A'): '弱勢'}\n",
                encoding="utf-8")
            source_py = root / "class_research_v2.py"
            source_py.write_text("# pairing source\n", encoding="utf-8")
            raw_json = root / "market.json"
            raw_json.write_text("{}", encoding="utf-8")
            signal = {"date": "2026-10-01", "stock_id": "1111", "signal_type": "A",
                      "recognition_time": "10:01"}
            labels, _ = _market_assignments([signal], raw_json, source_py, helper)
            self.assertEqual(labels[_identity(signal)], ("弱勢", "WEAK", ""))


class DateConcentrationTests(unittest.TestCase):
    def test_top_date_and_top_three_hit_shares(self):
        rows = [
            {"target": "D3", "dimension": "ALL", "stratum": "ALL", "signal_date": "d1", "input_n": 4, "hit_n": 3},
            {"target": "D3", "dimension": "ALL", "stratum": "ALL", "signal_date": "d2", "input_n": 2, "hit_n": 1},
            {"target": "D3", "dimension": "ALL", "stratum": "ALL", "signal_date": "d3", "input_n": 1, "hit_n": 0},
        ]
        result = _date_concentration(rows)[0]
        self.assertEqual(result["signal_dates_n"], 3)
        self.assertEqual(result["hit_dates_n"], 2)
        self.assertEqual(result["top_date_hit_share"], .75)
        self.assertEqual(result["top_3_dates_hit_share"], 1)


if __name__ == "__main__":
    unittest.main()
