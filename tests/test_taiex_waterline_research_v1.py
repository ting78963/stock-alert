import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from research.taiex_waterline_research_v1 import (
    _cross_events, _forward, _market_rows, _regime_analysis, load_history, run,
)
from taiex_market_history_v1 import completed_week_closes, normalize_daily


def synthetic_rows(n=180):
    start = date(2025, 1, 1)
    rows = []
    day = start
    i = 0
    while len(rows) < n:
        if day.weekday() < 5:
            # Deterministic close series with several crossings and enough daily/weekly history.
            close = 1000 + i * 0.12 + (8 if (i // 13) % 2 else -8) + (i % 5) * 0.4
            rows.append({"date": day.isoformat(), "close": round(close, 4)})
            i += 1
        day += timedelta(days=1)
    return rows


class WaterlineResearchTests(unittest.TestCase):
    def test_schema_and_duplicate_validation(self):
        rows = synthetic_rows(5)
        self.assertEqual(len(normalize_daily(rows + [rows[0]])), 5)
        bad = rows + [{"date": rows[0]["date"], "close": rows[0]["close"] + 1}]
        with self.assertRaises(ValueError):
            normalize_daily(bad)

    def test_weekly_ma_uses_completed_weeks_only(self):
        rows = synthetic_rows(120)
        enriched = _market_rows(rows)
        by_date = {r["date"]: r for r in enriched}
        # Assert exact match to the repository helper at representative boundaries.
        for raw in rows:
            d = date.fromisoformat(raw["date"])
            if d.weekday() not in (3, 4):
                continue
            canonical = completed_week_closes(rows[: rows.index(raw) + 1], d + timedelta(days=1))
            expected = sum(x["close"] for x in canonical[-20:]) / 20 if len(canonical) >= 20 else None
            actual = by_date[raw["date"]]["W20"]
            if expected is None:
                self.assertIsNone(actual)
            else:
                self.assertAlmostEqual(actual, expected)

    def test_all_32_regimes_including_zero_count(self):
        rows = _market_rows(synthetic_rows(180))
        combos, horizons, eligible, excluded = _regime_analysis(rows)
        self.assertEqual(len(combos), 32)
        self.assertEqual({r["bits_D5_D10_D20_D100_W20"] for r in combos},
                         {format(i, "05b") for i in range(32)})
        self.assertTrue(any(r["observations"] == 0 for r in combos))
        self.assertEqual(len(horizons), 32 * 5)
        self.assertEqual(eligible + excluded, len(rows))

    def test_signal_close_is_not_entry_price_and_horizon(self):
        rows = [{"date": f"2025-01-{i:02d}", "close": float(v)}
                for i, v in enumerate([100, 200, 210, 220, 230, 240], start=1)]
        result = _forward(rows, 0, 1)
        self.assertEqual(result["entry_date"], rows[1]["date"])
        self.assertEqual(result["exit_date"], rows[2]["date"])
        self.assertAlmostEqual(result["return_pct"], 5.0)
        self.assertIsNone(_forward(rows, 4, 1))

    def test_right_censored_horizons_not_losses(self):
        rows = _market_rows(synthetic_rows(115))
        combos, horizons, _, _ = _regime_analysis(rows)
        self.assertEqual(len(horizons), 160)
        self.assertTrue(any(x["right_censored_n"] > 0 for x in horizons))
        self.assertTrue(all(x["n"] + x["right_censored_n"] == x["eligible_regime_n"]
                            for x in horizons))

    def test_crossing_confirmations_and_censoring(self):
        closes = [100, 101, 102, 103, 101, 99, 98, 100, 103, 104, 102, 99, 98, 97, 96]
        closes += [100] * 11 + [101]  # End with an up-cross lacking 2/3 close confirmation.
        rows = [{"date": (date(2025, 1, 1) + timedelta(days=i)).isoformat(),
                 "close": float(c)} for i, c in enumerate(closes)]
        enriched = _market_rows(rows)
        events, summary = _cross_events(enriched)
        self.assertTrue(events)
        self.assertEqual(len(summary), 5 * 2 * 3)
        self.assertTrue(any(e["outcome"] == "CENSORED_CONFIRMATION" for e in events))
        self.assertTrue(all(e["false_5d"] is None or isinstance(e["false_5d"], bool) for e in events))

    def test_close_based_mae_mfe(self):
        rows = [{"date": f"2025-02-{i:02d}", "close": float(v)}
                for i, v in enumerate([100, 100, 110, 90, 120], start=1)]
        result = _forward(rows, 0, 3)
        self.assertAlmostEqual(result["mae_pct"], -10.0)
        self.assertAlmostEqual(result["mfe_pct"], 20.0)

    def test_full_run_emits_complete_csvs_and_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "taiex.json"
            out = root / "out"
            source.write_text(json.dumps({"schema": "taiex_daily_v1",
                                          "rows": synthetic_rows(180),
                                          "covered_through": "2025-12-31"}), encoding="utf-8")
            meta = run(source, out)
            self.assertEqual(meta["regime_combinations_emitted"], 32)
            for name in ("regime_combinations.csv", "regime_horizons.csv",
                         "crossing_events.csv", "crossing_summary.csv", "metadata.json", "REPORT.txt"):
                self.assertTrue((out / name).is_file(), name)
            self.assertEqual(len((out / "regime_combinations.csv").read_text(encoding="utf-8-sig").splitlines()), 33)


if __name__ == "__main__":
    unittest.main()

