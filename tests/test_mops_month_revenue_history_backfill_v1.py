from __future__ import annotations

from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from research.mops_month_revenue_history_backfill_v1 import (
    parse_archive_market_month, period_range, run_batch,
)
from research.mops_month_revenue_v1 import (
    MopsRevenueError, completed_archive_months, fetch_archive_csv,
)
from research.month_revenue_pilot_v1 import _create_schema


def csv_row(period: str, stock_id: str, amount: str = "1000") -> bytes:
    year, month = map(int, period.split("-"))
    roc_period = f"{year - 1911}/{month:02d}"
    return (
        "�X�����,1151207\n"
        "��Ʀ~��,���q�N��,���q�W��,��~���J-�����禬,��~���J-�W���禬,"
        "��~���J-�h�~�����禬,��~���J-�W�����W��(%),��~���J-�h�~�P��W��(%)\n"
        f"{roc_period},{stock_id},���q,{amount},900,800,11.1,25.0\n"
    ).encode("cp950")


def initialized_db(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        _create_schema(conn)
        conn.commit()


class MopsHistoricalBackfillTests(unittest.TestCase):
    def test_period_range_is_inclusive_and_validated(self):
        self.assertEqual(period_range("102/01", "2013-03"),
                         ["2013-01", "2013-02", "2013-03"])
        with self.assertRaisesRegex(MopsRevenueError, "period_range"):
            period_range("2014-01", "2013-12")

    def test_parser_keeps_full_historical_source_not_only_current_f10(self):
        parsed = parse_archive_market_month(
            csv_row("2013-01", "9999"), period="2013-01", market="sii",
            retrieved_on="2026-12-07", source_url="offline-fixture",
        )
        self.assertEqual(parsed["source_symbol_count"], 1)
        self.assertEqual(parsed["rows"][0]["stock_id"], "9999")
        self.assertIsNone(parsed["rows"][0]["first_observed_date"])
        self.assertFalse(parsed["rows"][0]["first_observed_date"])

    def test_bad_period_empty_source_and_duplicate_ids_fail_closed(self):
        with self.assertRaisesRegex(MopsRevenueError, "period_mismatch"):
            parse_archive_market_month(csv_row("2013-02", "2330"), period="2013-01",
                                       market="sii", retrieved_on="2026-12-07",
                                       source_url="fixture")
        empty = "��Ʀ~��,���q�N��,���q�W��,��~���J-�����禬\n".encode()
        with self.assertRaisesRegex(MopsRevenueError, "archive_market_period_empty"):
            parse_archive_market_month(empty, period="2013-01", market="sii",
                                       retrieved_on="2026-12-07", source_url="fixture")
        duplicate = (
            "��Ʀ~��,���q�N��,���q�W��,��~���J-�����禬,��~���J-�W���禬,"
            "��~���J-�h�~�����禬,��~���J-�W�����W��(%),��~���J-�h�~�P��W��(%)\n"
            "102/01,2330,���q,1000,900,800,11.1,25.0\n"
            "102/01,2330,���q,1000,900,800,11.1,25.0\n"
        ).encode("cp950")
        with self.assertRaisesRegex(MopsRevenueError, "duplicate_stock_period"):
            parse_archive_market_month(duplicate, period="2013-01", market="sii",
                                       retrieved_on="2026-12-07", source_url="fixture")

    def test_batch_resumes_and_does_not_reset_observation_or_transfer_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.sqlite3"
            initialized_db(db)
            now = [1_000_000.0]

            def clock():
                return now[0]

            def sleep(seconds):
                now[0] += seconds

            def fetcher(market, period, _confirmed):
                # The same issuer moves from listed to OTC between periods.
                if market == "sii" and period == "2013-01":
                    return csv_row(period, "2330"), "fixture:sii:2013-01"
                if market == "otc" and period == "2013-02":
                    return csv_row(period, "2330", "1100"), "fixture:otc:2013-02"
                sid = "2317" if market == "sii" else "6488"
                return csv_row(period, sid), f"fixture:{market}:{period}"

            with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 600 * 1024 * 1024
                first = run_batch(db, "2013-01", "2013-02", retrieved_on="2026-12-07",
                                  max_requests=4, permission_confirmed=True,
                                  fetcher=fetcher, now_fn=clock, sleep_fn=sleep,
                                  disk_reserve_bytes=0)
            self.assertEqual(first["status"], "PASS")
            self.assertEqual(first["requests_used"], 4)
            self.assertEqual(completed_archive_months(db), ["2013-01", "2013-02"])
            with closing(sqlite3.connect(db)) as conn:
                rows = conn.execute("SELECT revenue_year,revenue_month,first_observed_date,source "
                                    "FROM stock_month_revenue WHERE stock_id='2330' "
                                    "ORDER BY revenue_year,revenue_month").fetchall()
            self.assertEqual(rows, [
                (2013, 1, None, "MOPS_T21_SII_ARCHIVE_CSV"),
                (2013, 2, None, "MOPS_T21_OTC_ARCHIVE_CSV"),
            ])
            with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 600 * 1024 * 1024
                resumed = run_batch(db, "2013-01", "2013-02", retrieved_on="2026-12-08",
                                    max_requests=4, permission_confirmed=True,
                                    fetcher=lambda *_: self.fail("complete source was fetched again"),
                                    now_fn=clock, sleep_fn=sleep, disk_reserve_bytes=0)
            self.assertEqual(resumed["status"], "PASS")
            self.assertEqual(resumed["requests_used"], 0)
            self.assertEqual(len(resumed["skipped"]), 4)

    def test_historical_merge_preserves_existing_live_first_observed_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.sqlite3"
            initialized_db(db)
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("""INSERT INTO stock_month_revenue
                  (stock_id,revenue_year,revenue_month,provider_date,revenue,
                   first_observed_date,source)
                  VALUES('2330',2013,1,'2013-02-01',1234000,
                         '2026-12-01','MOPS_T21_SII_OPEN_DATA')""")
                conn.commit()
            now = [1_500_000.0]

            def clock():
                return now[0]

            def sleep(seconds):
                now[0] += seconds

            def fetcher(market, period, _confirmed):
                sid = "2330" if market == "sii" else "6488"
                amount = "1234" if market == "sii" else "900"
                return csv_row(period, sid, amount), f"fixture:{market}"

            with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 600 * 1024 * 1024
                result = run_batch(db, "2013-01", "2013-01", retrieved_on="2026-12-07",
                                   max_requests=2, permission_confirmed=True,
                                   fetcher=fetcher, now_fn=clock, sleep_fn=sleep,
                                   disk_reserve_bytes=0)
            self.assertEqual(result["status"], "PASS")
            with closing(sqlite3.connect(db)) as conn:
                row = conn.execute("SELECT revenue,first_observed_date,source "
                                   "FROM stock_month_revenue WHERE stock_id='2330' "
                                   "AND revenue_year=2013 AND revenue_month=1").fetchone()
            self.assertEqual(row, (1234000.0, "2026-12-01", "MOPS_T21_SII_ARCHIVE_CSV"))

    def test_partial_month_resumes_only_failed_board_and_bounded_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.sqlite3"
            initialized_db(db)
            now = [2_000_000.0]

            def clock():
                return now[0]

            def sleep(seconds):
                now[0] += seconds

            calls = {"sii": 0, "otc": 0}

            def flaky(market, period, _confirmed):
                calls[market] += 1
                if market == "otc" and calls[market] <= 2:
                    raise MopsRevenueError("mops_transport_error")
                return csv_row(period, "2330" if market == "sii" else "6488"), "fixture"

            with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 600 * 1024 * 1024
                partial = run_batch(db, "2013-01", "2013-01", retrieved_on="2026-12-07",
                                    max_requests=3, permission_confirmed=True,
                                    fetcher=flaky, now_fn=clock, sleep_fn=sleep,
                                    disk_reserve_bytes=0)
            self.assertEqual(partial["status"], "PARTIAL")
            self.assertEqual(partial["requests_used"], 3)
            self.assertEqual(calls, {"sii": 1, "otc": 2})
            with closing(sqlite3.connect(db)) as conn:
                failed = conn.execute("SELECT attempts,reason_code FROM "
                                      "mops_historical_backfill_failure").fetchone()
            self.assertEqual(failed, (2, "mops_transport_error"))

            with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 600 * 1024 * 1024
                resumed = run_batch(db, "2013-01", "2013-01", retrieved_on="2026-12-08",
                                    max_requests=1, permission_confirmed=True,
                                    fetcher=lambda market, period, _confirmed:
                                    (csv_row(period, "6488"), "fixture"),
                                    now_fn=clock, sleep_fn=sleep, disk_reserve_bytes=0)
            self.assertEqual(resumed["status"], "PASS")
            self.assertEqual(resumed["requests_used"], 1)
            self.assertEqual(len(resumed["skipped"]), 1)
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_month_revenue")
                                 .fetchone()[0], 2)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM mops_historical_backfill_failure")
                                 .fetchone()[0], 0)

    def test_request_bounded_batch_is_successful_but_reports_remaining_periods(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.sqlite3"
            initialized_db(db)
            now = [3_000_000.0]

            def clock():
                return now[0]

            def sleep(seconds):
                now[0] += seconds

            with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 600 * 1024 * 1024
                result = run_batch(
                    db, "2013-01", "2013-02", retrieved_on="2026-12-07",
                    max_requests=1, permission_confirmed=True,
                    fetcher=lambda market, period, _confirmed:
                    (csv_row(period, "2330" if market == "sii" else "6488"), "fixture"),
                    now_fn=clock, sleep_fn=sleep, disk_reserve_bytes=0,
                )
            self.assertEqual(result["status"], "BATCH_PASS")
            self.assertEqual(result["requests_used"], 1)
            self.assertEqual(result["remaining_periods"], ["2013-01", "2013-02"])
            self.assertEqual(completed_archive_months(db), [])

    def test_archive_permission_gate_stops_before_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "history.sqlite3"
            initialized_db(db)
            called = []
            result = run_batch(db, "2013-01", "2013-01", retrieved_on="2026-12-07",
                               permission_confirmed=False,
                               fetcher=lambda *args: called.append(args))
            self.assertEqual(result["status"], "STOPPED")
            self.assertEqual(result["reason"], "historical_archive_automation_not_confirmed")
            self.assertEqual(called, [])
            self.assertEqual(result["requests_used"], 0)
            with closing(sqlite3.connect(db)) as conn:
                tables = {r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("mops_historical_backfill_failure", tables)

    def test_archive_fetch_response_size_is_bounded(self):
        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self, limit):
                self.limit = limit
                return b"x" * limit

        response = Response()
        with self.assertRaisesRegex(MopsRevenueError, "payload_size_limit"):
            fetch_archive_csv("sii", "2013-01", permission_confirmed=True,
                              max_bytes=32, opener=lambda *_a, **_k: response)
        self.assertEqual(response.limit, 33)

    def test_requires_existing_history_database_and_caps_batch_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.sqlite3"
            with self.assertRaisesRegex(MopsRevenueError, "existing_history_database_missing"):
                run_batch(missing, "2013-01", "2013-01", retrieved_on="2026-12-07",
                          permission_confirmed=True)
            existing = Path(tmp) / "history.sqlite3"
            initialized_db(existing)
            with self.assertRaisesRegex(MopsRevenueError, "batch_request_limit"):
                run_batch(existing, "2013-01", "2013-01", retrieved_on="2026-12-07",
                          max_requests=13, permission_confirmed=True)


if __name__ == "__main__":
    unittest.main()
