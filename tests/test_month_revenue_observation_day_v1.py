from __future__ import annotations

from datetime import date
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing
from zipfile import ZipFile

from research.month_revenue_daily_v1 import (
    _create_schema, _upsert, acquisition_day_number, run_incremental,
)
from research.month_revenue_flex_prototype_v1 import build_flex_preview, load_revenue_display
from research.month_revenue_pilot_v1 import parse_provider_rows
from research.month_revenue_daily_v1 import create_snapshot_archive, merge_snapshot_db


def rows_for(stock_id: str, last_period="2026-11"):
    year, month = map(int, last_period.split("-"))
    idx = year * 12 + month - 1
    periods = [idx - n for n in range(14, -1, -1)]
    rows = []
    for p in periods:
        y, m0 = divmod(p, 12)
        m = m0 + 1
        next_y, next_m = (y + 1, 1) if m == 12 else (y, m + 1)
        rows.append({"date": f"{next_y:04d}-{next_m:02d}-01", "stock_id": stock_id,
                     "revenue_year": y, "revenue_month": m,
                     "revenue": float(1000 + p), "create_time": "SYNTHETIC"})
    return rows


class RevenueObservedDateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "revenue.sqlite3"
        with closing(sqlite3.connect(self.db)) as conn:
            _create_schema(conn)
            conn.commit()

    def tearDown(self):
        self.tmp.cleanup()

    def read_observed(self, sid, period):
        year, month = map(int, period.split("-"))
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT first_observed_date FROM stock_month_revenue "
                                "WHERE stock_id=? AND revenue_year=? AND revenue_month=?",
                                (sid, year, month)).fetchone()[0]

    def fetch_incremental(self, sid, target, today, data=None):
        data = data or rows_for(sid, target)
        clock = {"value": 1796500000.0}
        def advancing_clock():
            value = clock["value"]
            clock["value"] += 3600.0
            return value
        return run_incremental(self.db, [sid], target,
            lambda requested, start_date, **kwargs: data,
            max_requests=1, attempts=1, now_fn=advancing_clock,
            sleep_fn=lambda _seconds: None, as_of_date=today)

    def test_day_n_uses_natural_days_and_rejects_missing_or_future_dates(self):
        self.assertEqual(acquisition_day_number("2026-12-05", "2026-12-05"), 1)
        self.assertEqual(acquisition_day_number("2026-12-05", "2026-12-07"), 3)
        self.assertIsNone(acquisition_day_number(None, "2026-12-07"))
        self.assertIsNone(acquisition_day_number("2026-12-08", "2026-12-07"))

    def test_daily_increment_marks_only_current_target_period(self):
        result = self.fetch_incremental("2330", "2026-11", "2026-12-05")
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(self.read_observed("2330", "2026-11"), "2026-12-05")
        self.assertIsNone(self.read_observed("2330", "2026-10"))

    def test_historical_backfill_rows_remain_null(self):
        normalized, _ = parse_provider_rows("2330", rows_for("2330", "2024-12"))
        with closing(sqlite3.connect(self.db)) as conn:
            _upsert(conn, normalized)
            conn.commit()
        self.assertIsNone(self.read_observed("2330", "2024-12"))

    def test_new_revenue_month_starts_new_day_one_without_rewriting_previous(self):
        self.fetch_incremental("2330", "2026-11", "2026-12-05")
        next_data = rows_for("2330", "2026-12")
        result = self.fetch_incremental("2330", "2026-12", "2027-01-09", next_data)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(self.read_observed("2330", "2026-11"), "2026-12-05")
        self.assertEqual(self.read_observed("2330", "2026-12"), "2027-01-09")
        self.assertEqual(acquisition_day_number(self.read_observed("2330", "2026-12"),
                                                "2027-01-09"), 1)

    def test_repeat_update_and_revenue_correction_preserve_original_observed_date(self):
        self.fetch_incremental("2330", "2026-11", "2026-12-05")
        # A correction refreshes rows without assigning a new acquisition date.
        data = rows_for("2330", "2026-11")
        data[-1]["revenue"] = 999999.0
        run_incremental(self.db, ["2330"], "2026-11",
            lambda requested, start_date, **kwargs: data,
            max_requests=1, attempts=1, mode="correction", correction_months=1,
            # Advance the synthetic clock beyond the existing request limiter
            # window instead of disabling or bypassing its wait semantics.
            now_fn=lambda: 1796586400.0 + 3600.0, sleep_fn=lambda _seconds: None,
            as_of_date="2026-12-06")
        self.assertEqual(self.read_observed("2330", "2026-11"), "2026-12-05")
        with closing(sqlite3.connect(self.db)) as conn:
            got = conn.execute("SELECT revenue FROM stock_month_revenue WHERE stock_id='2330' "
                               "AND revenue_year=2026 AND revenue_month=11").fetchone()[0]
        self.assertEqual(got, 999999.0)

    def test_flex_prototype_shows_full_acquisition_date_day_n_and_source(self):
        self.fetch_incremental("2330", "2026-11", "2026-12-05")
        display = load_revenue_display(self.db, "2330", "2026-11", "2026-12-07")
        self.assertEqual(display["period_label"], "11月營收")
        self.assertEqual(display["acquired_label"], "12/05｜Day 3")
        card = build_flex_preview(self.db, "2330", "2026-11", "2026-12-07")
        serialized = str(card)
        self.assertIn("12/05｜Day 3", serialized)
        self.assertIn("資料來源：FinMind", serialized)
        self.assertIn("非官方公告日", serialized)

    def test_old_schema_migrates_additively_without_losing_rows(self):
        legacy = Path(self.tmp.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy)) as conn:
            conn.execute("CREATE TABLE stock_month_revenue(stock_id TEXT,revenue_year INTEGER,revenue_month INTEGER,provider_date TEXT,revenue REAL,yoy_pct REAL,mom_pct REAL,months_high INTEGER,create_time TEXT,PRIMARY KEY(stock_id,revenue_year,revenue_month))")
            conn.execute("INSERT INTO stock_month_revenue VALUES('2330',2026,11,'2026-12-01',100,NULL,NULL,NULL,NULL)")
            _create_schema(conn)
            row = conn.execute("SELECT revenue,first_observed_date FROM stock_month_revenue").fetchone()
            conn.commit()
        self.assertEqual(row, (100.0, None))

    def test_artifact_merge_transfers_and_preserves_first_observed_date(self):
        sid = "2330"
        source = Path(self.tmp.name) / "source.sqlite3"
        target = Path(self.tmp.name) / "target.sqlite3"
        archive = Path(self.tmp.name) / "snapshot.zip"
        snapshot = Path(self.tmp.name) / "month_revenue.sqlite3"
        for db in (source, target):
            with closing(sqlite3.connect(db)) as conn:
                _create_schema(conn)
                conn.commit()

        def put(db, observed, revenue):
            row, _ = parse_provider_rows(sid, rows_for(sid, "2026-11"))
            target_row = next(r for r in row if r["revenue_year"] == 2026 and r["revenue_month"] == 11)
            target_row["first_observed_date"] = observed
            target_row["revenue"] = revenue
            with closing(sqlite3.connect(db)) as conn:
                _upsert(conn, [target_row])
                conn.commit()

        put(source, "2026-12-05", 100.0)
        manifest = create_snapshot_archive(source, archive, [sid], target_period="2026-11",
                                           as_of_date="2026-12-05", data_class="SYNTHETIC_ONLY")
        with ZipFile(archive) as zf:
            zf.extract("month_revenue.sqlite3", self.tmp.name)
        merge_snapshot_db(target, snapshot, manifest, [sid], "2026-12-05")
        with closing(sqlite3.connect(target)) as conn:
            first = conn.execute("SELECT first_observed_date FROM stock_month_revenue "
                                 "WHERE stock_id=? AND revenue_year=2026 AND revenue_month=11",
                                 (sid,)).fetchone()[0]
        self.assertEqual(first, "2026-12-05")

        put(source, "2026-12-06", 101.0)
        manifest = create_snapshot_archive(source, archive, [sid], target_period="2026-11",
                                           as_of_date="2026-12-06", data_class="SYNTHETIC_ONLY")
        with ZipFile(archive) as zf:
            zf.extract("month_revenue.sqlite3", self.tmp.name)
        merge_snapshot_db(target, snapshot, manifest, [sid], "2026-12-06")
        with closing(sqlite3.connect(target)) as conn:
            revenue, first = conn.execute(
                "SELECT revenue,first_observed_date FROM stock_month_revenue "
                "WHERE stock_id=? AND revenue_year=2026 AND revenue_month=11", (sid,)
            ).fetchone()
        self.assertEqual(revenue, 101.0)
        self.assertEqual(first, "2026-12-05")


if __name__ == "__main__":
    unittest.main()
