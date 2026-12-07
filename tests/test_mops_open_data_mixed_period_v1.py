from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from research.mops_month_revenue_v1 import (
    MopsRevenueError, _preflight_market_conflicts, parse_open_data_snapshot,
    update_from_open_data,
)
from research.month_revenue_pilot_v1 import _create_schema

HEADER = (
    "資料年月,公司代號,公司名稱,營業收入-當月營收,營業收入-上月營收,"
    "營業收入-去年當月營收,營業收入-上月比較增減(%),營業收入-去年同月增減(%)\n"
)


def feed(rows, report_date="1151207"):
    return ("出表日期," + report_date + "\n" + HEADER + "\n".join(rows) + "\n").encode("cp950")


class MixedMonthOpenDataTests(unittest.TestCase):
    def test_mixed_months_are_grouped_by_stock_and_period(self):
        parsed = parse_open_data_snapshot(
            feed([
                "115/11,2330,台積電,100,90,80,11.1,25.0",
                "115/10,2317,鴻海,200,180,160,11.1,25.0",
            ]),
            symbols=["2330", "2317"], market="sii", retrieved_on="2026-12-07",
        )
        self.assertEqual(parsed["periods"], ["2026-10", "2026-11"])
        self.assertEqual(
            {(row["stock_id"], row["revenue_year"], row["revenue_month"])
             for row in parsed["rows"]},
            {("2330", 2026, 11), ("2317", 2026, 10)},
        )
        self.assertEqual(parsed["period_distribution"]["2026-10"]["source_row_count"], 1)
        self.assertEqual(parsed["period_distribution"]["2026-11"]["provider_report_date"], "1151207")
        self.assertTrue(all(row["first_observed_date"] is None for row in parsed["prior_rows"]))

    def test_blank_amount_is_not_zero_and_does_not_create_update(self):
        parsed = parse_open_data_snapshot(
            feed(["115/11,2330,台積電,,90,80,11.1,25.0"]),
            symbols=["2330"], market="sii", retrieved_on="2026-12-07",
        )
        self.assertEqual(parsed["period_distribution"]["2026-11"]["source_row_count"], 1)
        self.assertEqual(parsed["period_distribution"]["2026-11"]["valid_revenue_count"], 0)
        self.assertEqual(parsed["rows"], [])

    def test_duplicate_stock_period_remains_rejected(self):
        with self.assertRaisesRegex(MopsRevenueError, "duplicate_stock_period"):
            parse_open_data_snapshot(
                feed([
                    "115/11,2330,台積電,100,90,80,11,25",
                    "115/11,2330,台積電,101,90,80,12,25",
                ]),
                symbols=["2330"], market="sii", retrieved_on="2026-12-07",
            )

    def test_future_period_malformed_row_and_bad_columns_remain_rejected(self):
        with self.assertRaisesRegex(MopsRevenueError, "revenue_period_in_future"):
            parse_open_data_snapshot(
                feed(["116/01,2330,台積電,100,90,80,11,25"]),
                symbols=["2330"], market="sii", retrieved_on="2026-12-07",
            )
        with self.assertRaisesRegex(MopsRevenueError, "malformed_csv_row"):
            parse_open_data_snapshot(
                feed(["115/11,2330"]),
                symbols=["2330"], market="sii", retrieved_on="2026-12-07",
            )
        with self.assertRaisesRegex(MopsRevenueError, "open_data_columns_missing"):
            parse_open_data_snapshot(
                "資料年月,公司代號\n115/11,2330\n".encode("cp950"),
                symbols=["2330"], market="sii", retrieved_on="2026-12-07",
            )

    def test_explicit_current_row_must_agree_with_other_rows_prior_reference(self):
        with self.assertRaisesRegex(MopsRevenueError, "open_data_current_prior_conflict"):
            parse_open_data_snapshot(
                feed([
                    "115/11,2330,台積電,100,90,80,11,25",
                    "115/10,2330,台積電,91,80,70,11,25",
                ]),
                symbols=["2330"], market="sii", retrieved_on="2026-12-07",
            )

    def test_same_board_correction_allowed_but_cross_board_conflict_rejected(self):
        with tempfile.TemporaryDirectory(prefix="mops-cross-board-") as temp:
            db = Path(temp) / "history.sqlite3"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute(
                    "CREATE TABLE stock_month_revenue(stock_id TEXT,revenue_year INTEGER,"
                    "revenue_month INTEGER,revenue INTEGER,source TEXT,"
                    "PRIMARY KEY(stock_id,revenue_year,revenue_month))"
                )
                conn.execute(
                    "INSERT INTO stock_month_revenue VALUES(?,?,?,?,?)",
                    ("2330", 2026, 11, 100000, "MOPS_T21_SII_ARCHIVE_CSV"),
                )
                conn.commit()
            corrected = {
                "stock_id": "2330", "revenue_year": 2026,
                "revenue_month": 11, "revenue": 101000,
            }
            _preflight_market_conflicts(db, [corrected], "MOPS_T21_SII_OPEN_DATA")
            with closing(sqlite3.connect(db)) as conn:
                conn.execute(
                    "UPDATE stock_month_revenue SET source=? WHERE stock_id=?",
                    ("MOPS_T21_OTC_OPEN_DATA", "2330"),
                )
                conn.commit()
            with self.assertRaisesRegex(MopsRevenueError, "cross_market_month_conflict"):
                _preflight_market_conflicts(db, [corrected], "MOPS_T21_SII_OPEN_DATA")

    def test_each_symbol_advances_independently_and_preserves_first_observed(self):
        with tempfile.TemporaryDirectory(prefix="mops-mixed-update-") as temp:
            db = Path(temp) / "history.sqlite3"
            with closing(sqlite3.connect(db)) as conn:
                _create_schema(conn)
                conn.execute(
                    "INSERT INTO stock_month_revenue(stock_id,revenue_year,revenue_month,"
                    "provider_date,revenue,first_observed_date,source) VALUES(?,?,?,?,?,?,?)",
                    ("2330", 2026, 10, "2026-11-01", 90000, None, "MOPS_T21_SII"),
                )
                conn.execute(
                    "INSERT INTO stock_month_revenue(stock_id,revenue_year,revenue_month,"
                    "provider_date,revenue,first_observed_date,source) VALUES(?,?,?,?,?,?,?)",
                    ("2317", 2026, 11, "2026-12-01", 80000, "2026-12-06", "MOPS_T21_SII"),
                )
                conn.execute(
                    "INSERT INTO stock_month_revenue(stock_id,revenue_year,revenue_month,"
                    "provider_date,revenue,first_observed_date,source) VALUES(?,?,?,?,?,?,?)",
                    ("2454", 2026, 11, "2026-12-01", 70000, "2026-12-05", "MOPS_T21_SII"),
                )
                conn.commit()

            bodies = {
                "_L.csv": feed([
                    "115/11,2330,台積電,100,90,80,11,25",
                    "115/11,2317,鴻海,85,70,60,21,41",
                    "115/10,2454,聯發科,65,60,55,8,18",
                ]),
                "_O.csv": feed(["115/11,5483,中美晶,50,40,30,25,67"]),
            }
            captured = []

            def fetch(url):
                return bodies["_O.csv" if url.endswith("_O.csv") else "_L.csv"]

            def merge(_db_path, parsed, **_kwargs):
                captured.extend(parsed["rows"])
                return {"status": "PASS"}

            with patch("research.mops_month_revenue_v1.merge_market_month", side_effect=merge):
                result = update_from_open_data(
                    db, ["2330", "2317", "2454", "5483"],
                    retrieved_on="2026-12-07", fetcher=fetch,
                )

            self.assertEqual(result["status"], "PASS")
            self.assertEqual(result["markets"]["sii"]["current_correction_count"], 1)
            self.assertEqual(result["markets"]["sii"]["prior_correction_count"], 0)
            row = {(r["stock_id"], r["revenue_month"]): r for r in captured}
            self.assertEqual(row[("2330", 11)]["first_observed_date"], "2026-12-07")
            self.assertIsNone(row[("2454", 10)]["first_observed_date"])
            self.assertIsNone(row[("2317", 11)]["first_observed_date"])
            self.assertEqual(row[("5483", 11)]["first_observed_date"], "2026-12-07")
            # Previous-month columns are references, not new filings.
            self.assertEqual(
                sum(item["new_filing_count"] for item in result["markets"].values()), 2
            )
            with closing(sqlite3.connect(db)) as conn:
                distribution = conn.execute(
                    "SELECT market,revenue_period,source_row_count,provider_report_date "
                    "FROM mops_daily_source_period_distribution "
                    "ORDER BY market,revenue_period"
                ).fetchall()
            self.assertIn(("sii", "2026-10", 1, "1151207"), distribution)
            self.assertIn(("sii", "2026-11", 2, "1151207"), distribution)

    def test_old_period_rows_do_not_delete_newer_period_rows(self):
        # The updater submits old and new periods separately; the established
        # composite key keeps the newer month intact while old rows remain usable.
        with tempfile.TemporaryDirectory(prefix="mops-period-order-") as temp:
            db = Path(temp) / "history.sqlite3"
            with closing(sqlite3.connect(db)) as conn:
                _create_schema(conn)
                conn.execute(
                    "INSERT INTO stock_month_revenue(stock_id,revenue_year,revenue_month,"
                    "provider_date,revenue,first_observed_date,source) VALUES(?,?,?,?,?,?,?)",
                    ("2330", 2026, 11, "2026-12-01", 110000, "2026-12-06", "MOPS_T21_SII"),
                )
                conn.commit()
            rows = parse_open_data_snapshot(
                feed(["115/10,2330,台積電,90000,85000,80000,5,12"]),
                symbols=["2330"], market="sii", retrieved_on="2026-12-07",
            )["rows"]
            self.assertEqual(rows[0]["revenue_month"], 10)
            self.assertIsNone(rows[0]["first_observed_date"])
            with closing(sqlite3.connect(db)) as conn:
                latest = conn.execute(
                    "SELECT revenue_month,revenue,first_observed_date FROM stock_month_revenue "
                    "WHERE stock_id=? ORDER BY revenue_year DESC,revenue_month DESC LIMIT 1",
                    ("2330",),
                ).fetchone()
            self.assertEqual(latest, (11, 110000.0, "2026-12-06"))


if __name__ == "__main__":
    unittest.main()
