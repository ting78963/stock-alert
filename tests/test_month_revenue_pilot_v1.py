import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from research.month_revenue_pilot_v1 import (
    RevenuePilotError, load_symbol_roster, parse_provider_rows, run_pilot,
)


def sample_rows(stock_id="2330"):
    out = []
    for year in (2024, 2025):
        for month in range(1, 13):
            next_year, next_month = ((year + 1, 1) if month == 12 else (year, month + 1))
            out.append({
                "date": f"{next_year:04d}-{next_month:02d}-01",
                "stock_id": stock_id, "revenue": year * 100 + month,
                "revenue_month": month, "revenue_year": year,
                "create_time": "",
            })
    return out


class MonthRevenuePilotTests(unittest.TestCase):
    def test_formula_fields_use_calendar_month_identity_and_have_warmup_nulls(self):
        rows, span = parse_provider_rows("2330", sample_rows())
        self.assertEqual(len(rows), 24)
        self.assertEqual(span["gaps"], 0)
        self.assertIsNone(rows[0]["yoy_pct"])
        self.assertIsNone(rows[0]["mom_pct"])
        self.assertIsNone(rows[0]["months_high"])
        self.assertAlmostEqual(rows[12]["yoy_pct"], ((2025 * 100 + 1) / (2024 * 100 + 1) - 1) * 100)
        self.assertIsNotNone(rows[-1]["mom_pct"])
        self.assertEqual(rows[12]["months_high"], 12)
        self.assertEqual(rows[-1]["months_high"], 23)

    def test_provider_date_and_stock_identity_are_required(self):
        rows = sample_rows()
        rows[0]["stock_id"] = "2317"
        with self.assertRaisesRegex(RevenuePilotError, "stock_identity_mismatch"):
            parse_provider_rows("2330", rows)
        rows = sample_rows()
        rows[0]["date"] = "2024-01-01"
        with self.assertRaisesRegex(RevenuePilotError, "provider_date_period_mismatch"):
            parse_provider_rows("2330", rows)

    def test_duplicate_periods_and_nonfinite_values_are_rejected(self):
        rows = sample_rows()
        rows.append(dict(rows[0]))
        with self.assertRaisesRegex(RevenuePilotError, "duplicate_revenue_period"):
            parse_provider_rows("2330", rows)
        rows = sample_rows()
        rows[0]["revenue"] = float("nan")
        with self.assertRaisesRegex(RevenuePilotError, "nonfinite_revenue"):
            parse_provider_rows("2330", rows)

    def test_missing_calendar_period_keeps_mom_and_high_unknown(self):
        rows = sample_rows()
        rows = [r for r in rows if not (r["revenue_year"] == 2025 and r["revenue_month"] == 6)]
        normalized, span = parse_provider_rows("2330", rows)
        june = next(r for r in normalized if r["revenue_year"] == 2025 and r["revenue_month"] == 7)
        self.assertEqual(span["gaps"], 1)
        self.assertIsNone(june["mom_pct"])
        self.assertIsNone(june["months_high"])

    def test_sqlite_primary_key_upsert_and_null_indicators(self):
        rows, _ = parse_provider_rows("2330", sample_rows())
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "pilot.sqlite3"
            conn = sqlite3.connect(db)
            conn.execute("BEGIN")
            from research.month_revenue_pilot_v1 import _upsert
            _upsert(conn, rows)
            conn.commit()
            count = conn.execute("SELECT COUNT(*) FROM stock_month_revenue").fetchone()[0]
            null_yoy = conn.execute("SELECT yoy_pct FROM stock_month_revenue ORDER BY revenue_year,revenue_month LIMIT 1").fetchone()[0]
            self.assertEqual(count, 24)
            self.assertIsNone(null_yoy)
            conn.close()

    def test_pilot_requires_exactly_ten_unique_symbols_and_is_atomic(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "pilot.sqlite3"
            fake_calls = []
            def fetch(sid, start_date, **kwargs):
                fake_calls.append(sid)
                return sample_rows(sid)
            summary = run_pilot([f"{i:04d}" for i in range(10)], db, request_fn=fetch)
            self.assertEqual(summary["symbols_stored"], 10)
            self.assertEqual(summary["rows_stored"], 240)
            self.assertEqual(len(fake_calls), 10)
            with self.assertRaisesRegex(RevenuePilotError, "pilot_requires_10_unique_symbols"):
                run_pilot(["2330"], db, request_fn=fetch)

    def test_bad_provider_response_rolls_back_entire_pilot_batch(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "pilot.sqlite3"
            calls = 0
            def fetch(sid, start_date, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 4:
                    return [{"date":"bad","stock_id":sid,"revenue":1,
                             "revenue_month":1,"revenue_year":2025}]
                return sample_rows(sid)
            with self.assertRaises(RevenuePilotError):
                run_pilot([f"{i:04d}" for i in range(10)], db, request_fn=fetch)
            conn = sqlite3.connect(db)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='stock_month_revenue'").fetchone()[0], 0)
            conn.close()

    def test_f10_roster_loader_validates_and_sorts(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "symbols.json"
            p.write_text(json.dumps({"count":3,"symbols":["2412","1101","2330"]}), encoding="utf-8")
            self.assertEqual(load_symbol_roster(p), ["1101","2330","2412"])
            p.write_text(json.dumps({"symbols":["2330","2330"]}), encoding="utf-8")
            with self.assertRaisesRegex(RevenuePilotError, "invalid_f10_symbol_roster"):
                load_symbol_roster(p)


if __name__ == "__main__":
    unittest.main()
