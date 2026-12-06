import sqlite3
import tempfile
import unittest
from pathlib import Path

from research.month_revenue_backfill_v1 import run_backfill
from research.month_revenue_pilot_v1 import RevenuePilotError
from tests.test_month_revenue_pilot_v1 import sample_rows


class FakeClock:
    def __init__(self, value=1_800_000_000.0):
        self.value = value
        self.sleeps = []

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += seconds


class MonthRevenueBackfillTests(unittest.TestCase):
    def test_partial_run_resumes_without_requerying_completed_symbols(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "stage.sqlite3"
            symbols = ["1101", "1301", "2330"]
            calls = []
            clock = FakeClock()

            def fetch(sid, *_args, **_kwargs):
                calls.append(sid)
                return sample_rows(sid)

            first = run_backfill(symbols, db, max_requests=2, request_fn=fetch,
                                 now_fn=clock.now, sleep_fn=clock.sleep)
            second = run_backfill(symbols, db, max_requests=2, request_fn=fetch,
                                  now_fn=clock.now, sleep_fn=clock.sleep)
            self.assertEqual(first["status"], "PARTIAL")
            self.assertEqual(first["completed_symbols"], 2)
            self.assertEqual(second["status"], "COMPLETE")
            self.assertEqual(calls, symbols)
            self.assertEqual(second["period_rows_stored"], 72)

    def test_each_symbol_commit_is_atomic_and_failed_symbol_is_resumable(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "stage.sqlite3"
            symbols = ["1101", "1301", "2330"]
            calls = []
            clock = FakeClock()

            def fetch(sid, *_args, **_kwargs):
                calls.append(sid)
                if sid == "1301":
                    raise RevenuePilotError("provider_transport_error")
                return sample_rows(sid)

            first = run_backfill(symbols, db, max_requests=3, request_fn=fetch,
                                 now_fn=clock.now, sleep_fn=clock.sleep)
            self.assertEqual(first["status"], "PARTIAL")
            self.assertEqual(first["completed_symbols"], 2)
            self.assertEqual(first["period_rows_stored"], 48)
            conn = sqlite3.connect(db)
            try:
                self.assertEqual(conn.execute("SELECT status FROM month_revenue_backfill_progress WHERE stock_id='1301'").fetchone()[0], "ERROR")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_month_revenue WHERE stock_id='1301'").fetchone()[0], 0)
            finally:
                conn.close()

    def test_rate_limit_uses_persisted_request_history(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "stage.sqlite3"
            clock = FakeClock()
            symbols = ["1101", "1301", "2330"]
            calls = []

            def fetch(sid, *_args, **_kwargs):
                calls.append(sid)
                return sample_rows(sid)

            result = run_backfill(symbols, db, requests_per_hour=2, max_requests=3,
                                  request_fn=fetch, now_fn=clock.now, sleep_fn=clock.sleep)
            self.assertEqual(result["status"], "COMPLETE")
            self.assertEqual(len(calls), 3)
            self.assertTrue(clock.sleeps)
            self.assertGreaterEqual(sum(clock.sleeps), 3599)
            conn = sqlite3.connect(db)
            try:
                self.assertLessEqual(conn.execute("SELECT COUNT(*) FROM month_revenue_backfill_requests").fetchone()[0], 2)
            finally:
                conn.close()

    def test_provider_quota_error_stops_batch_and_never_retries_blindly(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "stage.sqlite3"
            calls = []
            clock = FakeClock()

            def fetch(sid, *_args, **_kwargs):
                calls.append(sid)
                if sid == "1301":
                    raise RevenuePilotError("provider_http_429")
                return sample_rows(sid)

            result = run_backfill(["1101", "1301", "2330"], db, request_fn=fetch,
                                  now_fn=clock.now, sleep_fn=clock.sleep)
            self.assertEqual(result["status"], "PARTIAL")
            self.assertEqual(calls, ["1101", "1301"])
            self.assertEqual(result["completed_symbols"], 1)
            self.assertEqual(result["error_symbols"], 1)

    def test_auth_and_quota_http_errors_all_stop_the_current_batch(self):
        for status_code in (401, 403, 429):
            with self.subTest(status_code=status_code), tempfile.TemporaryDirectory() as td:
                db = Path(td) / "stage.sqlite3"
                calls = []
                clock = FakeClock()

                def fetch(sid, *_args, **_kwargs):
                    calls.append(sid)
                    if sid == "1301":
                        raise RevenuePilotError(f"provider_http_{status_code}")
                    return sample_rows(sid)

                result = run_backfill(["1101", "1301", "2330"], db, request_fn=fetch,
                                      now_fn=clock.now, sleep_fn=clock.sleep)
                self.assertEqual(result["status"], "PARTIAL")
                self.assertEqual(calls, ["1101", "1301"])
                self.assertEqual(result["completed_symbols"], 1)

    def test_database_rejects_different_roster_identity(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "stage.sqlite3"
            clock = FakeClock()
            fetch = lambda sid, *_args, **_kwargs: sample_rows(sid)
            run_backfill(["1101", "1301"], db, max_requests=1, request_fn=fetch,
                         now_fn=clock.now, sleep_fn=clock.sleep)
            with self.assertRaisesRegex(RevenuePilotError, "backfill_database_identity_mismatch"):
                run_backfill(["1101", "2330"], db, request_fn=fetch,
                             now_fn=clock.now, sleep_fn=clock.sleep)

    def test_full_f10_sized_mock_roster_completes_with_checkpoint_counts(self):
        db = "file:month-revenue-f10-scale?mode=memory&cache=shared"
        symbols = [str(i).zfill(4) for i in range(1000, 2447)]
        clock = FakeClock()

        def fetch(sid, *_args, **_kwargs):
            return [{"date": "2025-02-01", "stock_id": sid,
                     "revenue": 100, "revenue_month": 1,
                     "revenue_year": 2025, "create_time": ""}]

        result = run_backfill(
            symbols, db, requests_per_hour=250, request_fn=fetch,
            now_fn=clock.now, sleep_fn=clock.sleep)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(result["roster_symbols"], 1447)
        self.assertEqual(result["completed_symbols"], 1447)
        self.assertEqual(result["requests_this_run"], 1447)
        self.assertEqual(result["period_rows_stored"], 1447)

    def test_attempts_are_bounded_and_retry_requires_explicit_flag(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "stage.sqlite3"
            symbols = ["1101"]
            calls = []
            clock = FakeClock()

            def fail(sid, *_args, **_kwargs):
                calls.append(sid)
                raise RevenuePilotError("provider_transport_error")

            first = run_backfill(symbols, db, max_attempts=1, request_fn=fail,
                                 now_fn=clock.now, sleep_fn=clock.sleep)
            second = run_backfill(symbols, db, max_attempts=1, request_fn=fail,
                                  now_fn=clock.now, sleep_fn=clock.sleep)
            third = run_backfill(symbols, db, max_attempts=1, retry_failed=True, request_fn=fail,
                                 now_fn=clock.now, sleep_fn=clock.sleep)
            self.assertEqual(first["requests_this_run"], 1)
            self.assertEqual(second["requests_this_run"], 0)
            self.assertEqual(third["requests_this_run"], 1)
            self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
