import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

from research.month_revenue_actions_v1 import main as actions_main, make_synthetic_db
from research.month_revenue_artifact_v1 import (
    RevenueArtifactError, _extract, pull_latest_and_merge,
    restore_latest_staging_db,
)
from research.month_revenue_daily_v1 import (
    MonthRevenueError, _create_schema, _upsert, create_snapshot_archive,
    correction_due, merge_snapshot_db, pending_symbols, run_incremental,
    sync_summary, target_period_for_day,
)
from research.monthly_maintenance_report_v1 import daily_tick
from research.month_revenue_pilot_v1 import RevenuePilotError
from research.snowyowl_chip_sync_v1 import load_f10_symbols

TPE = ZoneInfo("Asia/Taipei")
DAY = "2026-12-04"
TARGET = "2026-11"


def revenue_row(sid, period, value=100.0):
    year, month = map(int, period.split("-"))
    ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
    return [{"stock_id": sid, "revenue_year": year, "revenue_month": month,
             "date": f"{ny:04d}-{nm:02d}-01", "revenue": value, "create_time": "fixture"}]


class Clock:
    def __init__(self, value=10000):
        self.value = value

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class FakeResponse:
    def __init__(self, body, status=200):
        self.body, self.status = body, status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]


class FakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def open(self, request, timeout=None):
        self.calls.append((request, timeout))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return FakeResponse(item)


class MonthRevenueIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.symbols = [f"{1000+i:04d}" for i in range(12)]
        self.roster = self.root / "symbols.json"
        self.roster.write_text(json.dumps({"symbols": self.symbols}), encoding="utf-8")
        self.target_db = self.root / "target.sqlite3"
        self.source_db = self.root / "source.sqlite3"
        with sqlite3.connect(self.target_db) as conn:
            conn.execute("CREATE TABLE existing(value TEXT)")
        with sqlite3.connect(self.source_db) as conn:
            _create_schema(conn)

    def tearDown(self):
        self.temp.cleanup()

    def _archive(self, db_path=None, data_class="SYNTHETIC_ONLY"):
        path = db_path or self.source_db
        with sqlite3.connect(path) as conn:
            _create_schema(conn)
            rows = []
            for sid in self.symbols:
                rows.extend(__import__("research.month_revenue_pilot_v1", fromlist=["parse_provider_rows"])
                            .parse_provider_rows(sid, revenue_row(sid, TARGET))[0])
            _upsert(conn, rows)
        out = self.root / "month-revenue.zip"
        return out, create_snapshot_archive(
            path, out, self.symbols, target_period=TARGET, as_of_date=DAY,
            data_class=data_class,
            update_summary={"source": "SYNTHETIC", "updated_symbols": self.symbols,
                            "pending_symbols": [], "failed_symbols": []})

    def test_target_month_and_pending_list_advance_to_next_cycle(self):
        self.assertEqual(target_period_for_day("2026-12-04"), "2026-11")
        self.assertEqual(pending_symbols(["1001", "1002"], TARGET,
                                        {"1001": "2026-10", "1002": TARGET}), ["1001"])
        self.assertTrue(correction_due(None, DAY))
        self.assertFalse(correction_due("2026-10-01", DAY))
        self.assertTrue(correction_due("2026-08-01", DAY))
        self.assertEqual(target_period_for_day("2027-01-05"), "2026-12")

    def test_incremental_updates_only_pending_and_resumes_monthly_cycle(self):
        with sqlite3.connect(self.source_db) as conn:
            rows = []
            from research.month_revenue_pilot_v1 import parse_provider_rows
            for sid in self.symbols:
                rows.extend(parse_provider_rows(sid, revenue_row(sid, "2026-10"))[0])
            _upsert(conn, rows)
        clock = Clock()
        requested = []

        def request(sid, start_date, **kwargs):
            requested.append((sid, start_date))
            return revenue_row(sid, TARGET)

        summary = run_incremental(self.source_db, self.symbols, TARGET, request,
                                  max_requests=12, attempts=1, now_fn=clock.now,
                                  sleep_fn=clock.sleep, as_of_date=DAY)
        self.assertEqual(summary["status"], "COMPLETE")
        self.assertEqual(summary["requests"], 12)
        self.assertEqual(len(requested), 12)
        self.assertTrue(all(start == "2026-12-01" for _, start in requested))
        self.assertEqual(sync_summary(self.source_db, self.symbols, TARGET)["pending"], 0)
        next_month = "2026-12"
        self.assertEqual(pending_symbols(self.symbols, next_month,
                         {sid: TARGET for sid in self.symbols}), self.symbols)

    def test_pending_incremental_fills_month_gaps_before_current_target(self):
        from research.month_revenue_pilot_v1 import parse_provider_rows
        sid = self.symbols[0]
        with closing(sqlite3.connect(self.source_db)) as conn:
            _upsert(conn, parse_provider_rows(sid, revenue_row(sid, "2026-08"))[0])
            conn.commit()
        observed = []

        def request(stock_id, start_date, **kwargs):
            observed.append(start_date)
            return [row for period in ("2026-09", "2026-10", TARGET)
                    for row in revenue_row(stock_id, period)]

        summary = run_incremental(self.source_db, [sid], TARGET, request,
            max_requests=1, attempts=1, as_of_date=DAY)
        self.assertEqual(observed, ["2026-10-01"])
        self.assertEqual(summary["status"], "COMPLETE")
        with closing(sqlite3.connect(self.source_db)) as conn:
            periods = conn.execute("SELECT revenue_year,revenue_month FROM stock_month_revenue "
                                   "WHERE stock_id=? ORDER BY revenue_year,revenue_month", (sid,)).fetchall()
        self.assertEqual(periods, [(2026, 8), (2026, 9), (2026, 10), (2026, 11)])

    def test_run_request_cap_and_provider_rate_limit_fail_closed(self):
        clock = Clock()
        calls = []

        def request(sid, *args, **kwargs):
            calls.append(sid)
            if len(calls) == 2:
                raise RevenuePilotError("provider_http_429")
            return revenue_row(sid, TARGET)

        summary = run_incremental(self.source_db, self.symbols[:4], TARGET, request,
                                  max_requests=4, attempts=2, now_fn=clock.now,
                                  sleep_fn=clock.sleep, as_of_date=DAY)
        self.assertEqual(summary["requests"], 2)
        self.assertEqual(summary["failed_symbols"], [self.symbols[1]])
        self.assertGreater(len(summary["pending_symbols"]), 0)

    def test_pending_request_cursor_rotates_after_daily_cap(self):
        clock = Clock()
        first, second = [], []

        def no_data(target):
            def request(sid, *args, **kwargs):
                target.append(sid)
                return []
            return request

        run_incremental(self.source_db, self.symbols, TARGET, no_data(first),
                        max_requests=3, attempts=1, now_fn=clock.now,
                        sleep_fn=clock.sleep, as_of_date=DAY)
        run_incremental(self.source_db, self.symbols, TARGET, no_data(second),
                        max_requests=3, attempts=1, now_fn=clock.now,
                        sleep_fn=clock.sleep, as_of_date=DAY)
        self.assertEqual(first, self.symbols[:3])
        self.assertEqual(second, self.symbols[3:6])

    def test_low_frequency_correction_check_is_per_symbol_and_resumable(self):
        clock = Clock()
        called = []

        def request(sid, start_date, **kwargs):
            called.append((sid, start_date))
            return []

        summary = run_incremental(self.source_db, self.symbols[:2], TARGET, request,
                                  max_requests=1, attempts=1, mode="correction",
                                  correction_months=12, as_of_date=DAY,
                                  now_fn=clock.now, sleep_fn=clock.sleep)
        self.assertEqual(called[0][1], "2025-12-01")
        self.assertEqual(len(called), 1)
        self.assertEqual(len(summary["correction_pending_symbols"]), 1)
        second = run_incremental(self.source_db, self.symbols[:2], TARGET, request,
                                 max_requests=2, attempts=1, mode="correction",
                                 correction_months=12, as_of_date=DAY,
                                 now_fn=clock.now, sleep_fn=clock.sleep)
        self.assertEqual(second["status"], "COMPLETE")
        self.assertEqual(len(called), 2)

    def test_full_synthetic_archive_private_artifact_mock_download_and_atomic_merge(self):
        out, manifest = self._archive()
        with zipfile.ZipFile(out) as archive:
            raw_zip = archive.read("month_revenue.sqlite3")
            manifest_raw = archive.read("manifest.json")
        transport = io.BytesIO()
        with zipfile.ZipFile(transport, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("month_revenue.sqlite3", raw_zip)
            archive.writestr("manifest.json", manifest_raw)
        metadata = json.dumps({"artifacts": [{"id": 910, "name": "month-revenue",
            "expired": False, "size_in_bytes": len(transport.getvalue()),
            "created_at": "2026-12-04T13:00:00Z",
            "workflow_run": {"head_branch": "main"}}]}).encode()
        opener = FakeOpener([metadata, transport.getvalue()])
        # F10 file is a normal SQLite member DB, read-only on the consumer.
        f10_db = self.root / "f10.sqlite3"
        with sqlite3.connect(f10_db) as conn:
            conn.execute("CREATE TABLE member(symbol TEXT PRIMARY KEY)")
            conn.executemany("INSERT INTO member VALUES(?)", [(sid,) for sid in self.symbols])
        result = pull_latest_and_merge(self.target_db, f10_db,
            "ting78963/snowyowl-chip-probe-test", "month-revenue", "mock-token",
            DAY, branch="main", opener=opener)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["data_class"], "SYNTHETIC_ONLY")
        self.assertEqual(result["stored_rows"], 12)
        self.assertEqual(len(opener.calls), 2)
        with sqlite3.connect(self.target_db) as conn:
            count = conn.execute("SELECT COUNT(*) FROM stock_month_revenue").fetchone()[0]
            source = conn.execute("SELECT value FROM month_revenue_sync_meta WHERE key='source'").fetchone()[0]
        self.assertEqual(count, 12)
        self.assertEqual(source, "SYNTHETIC")

    def test_1447_symbol_synthetic_snapshot_is_complete_and_bounded(self):
        symbols = [f"{1000+i:04d}" for i in range(1447)]
        db = self.root / "synthetic-1447.sqlite3"
        make_synthetic_db(db, symbols, TARGET)
        archive = self.root / "synthetic-1447.zip"
        manifest = create_snapshot_archive(
            db, archive, symbols, target_period=TARGET, as_of_date=DAY,
            data_class="SYNTHETIC_ONLY",
            update_summary={"source": "SYNTHETIC", "updated_symbols": symbols,
                            "pending_symbols": [], "failed_symbols": []})
        self.assertEqual(manifest["f10_symbol_count"], 1447)
        self.assertEqual(manifest["data_class"], "SYNTHETIC_ONLY")
        self.assertTrue(archive.is_file())
        with sqlite3.connect(db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(DISTINCT stock_id) FROM stock_month_revenue").fetchone()[0], 1447)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_month_revenue").fetchone()[0], 1447 * 13)

    def test_actions_cli_synthetic_produces_artifact_without_external_credentials(self):
        out = self.root / "cli-snapshot.zip"
        log = StringIO()
        with redirect_stdout(log):
            rc = actions_main(["--symbols-file", str(self.roster), "--db", str(self.root / "cli.sqlite3"),
                "--artifact-output", str(out), "--as-of-date", DAY,
                "--target-period", TARGET, "--mode", "synthetic"])
        self.assertEqual(rc, 0)
        self.assertTrue(out.is_file())
        result = json.loads(log.getvalue())
        self.assertEqual(result["data_class"], "SYNTHETIC_ONLY")
        self.assertEqual(result["requests"], 0)

    def test_actions_restores_prior_private_snapshot_for_resume(self):
        out, _ = self._archive()
        with zipfile.ZipFile(out) as archive:
            db_raw = archive.read("month_revenue.sqlite3")
            manifest_raw = archive.read("manifest.json")
        transport = io.BytesIO()
        with zipfile.ZipFile(transport, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("month_revenue.sqlite3", db_raw)
            archive.writestr("manifest.json", manifest_raw)
        metadata = json.dumps({"artifacts": [{"id": 911, "name": "month-revenue",
            "expired": False, "size_in_bytes": len(transport.getvalue()),
            "created_at": "2026-12-04T13:00:00Z",
            "workflow_run": {"head_branch": "main"}}]}).encode()
        opener = FakeOpener([metadata, transport.getvalue()])
        target = self.root / "resumed.sqlite3"
        restored = restore_latest_staging_db(target,
            "ting78963/snowyowl-chip-probe-test", "month-revenue", "mock-token",
            branch="main", opener=opener)
        self.assertEqual(restored["status"], "PASS")
        with closing(sqlite3.connect(target)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_month_revenue").fetchone()[0], 12)
        self.assertEqual(len(opener.calls), 2)

    def test_roster_mismatch_rejects_before_target_write(self):
        out, _ = self._archive()
        with zipfile.ZipFile(out) as archive:
            db_raw, manifest_raw = archive.read("month_revenue.sqlite3"), archive.read("manifest.json")
        db_copy = self.root / "copy.sqlite3"
        db_copy.write_bytes(db_raw)
        manifest = json.loads(manifest_raw)
        with self.assertRaisesRegex(MonthRevenueError, "snapshot_f10_roster_mismatch"):
            merge_snapshot_db(self.target_db, db_copy, manifest,
                              self.symbols[:-1] + ["9999"], DAY)
        with sqlite3.connect(self.target_db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='stock_month_revenue'").fetchone()[0], 0)

    def test_stale_artifact_and_sqlite_trigger_failure_rollback(self):
        out, _ = self._archive()
        with zipfile.ZipFile(out) as archive:
            db_raw, manifest_raw = archive.read("month_revenue.sqlite3"), archive.read("manifest.json")
        older_db = self.root / "older.sqlite3"
        with closing(sqlite3.connect(older_db)) as conn:
            _create_schema(conn)
            from research.month_revenue_pilot_v1 import parse_provider_rows
            rows = []
            for sid in self.symbols:
                rows.extend(parse_provider_rows(sid, revenue_row(sid, "2026-10"))[0])
            _upsert(conn, rows)
            conn.commit()
        stale_archive = self.root / "older.zip"
        stale_manifest = create_snapshot_archive(
            older_db, stale_archive, self.symbols, target_period="2026-10", as_of_date=DAY,
            data_class="SYNTHETIC_ONLY", update_summary={"source": "SYNTHETIC"})
        with zipfile.ZipFile(stale_archive) as archive:
            stale_db_raw = archive.read("month_revenue.sqlite3")
        stale_source = self.root / "stale-source.sqlite3"
        stale_source.write_bytes(stale_db_raw)
        with closing(sqlite3.connect(self.target_db)) as conn:
            conn.execute("CREATE TABLE month_revenue_sync_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            conn.execute("INSERT INTO month_revenue_sync_meta VALUES('target_period','2026-11')")
            conn.commit()
        with self.assertRaisesRegex(MonthRevenueError, "stale_revenue_snapshot"):
            merge_snapshot_db(self.target_db, stale_source, stale_manifest, self.symbols, DAY)
        with closing(sqlite3.connect(self.target_db)) as conn:
            conn.execute("CREATE TABLE stock_month_revenue(stock_id TEXT NOT NULL,revenue_year INTEGER NOT NULL,revenue_month INTEGER NOT NULL,provider_date TEXT NOT NULL,revenue REAL NOT NULL,yoy_pct REAL NULL,mom_pct REAL NULL,months_high INTEGER NULL,create_time TEXT NULL,PRIMARY KEY(stock_id,revenue_year,revenue_month))")
            conn.execute("CREATE TRIGGER block_insert BEFORE INSERT ON stock_month_revenue BEGIN SELECT RAISE(ABORT,'test'); END")
            conn.commit()
        with self.assertRaisesRegex(MonthRevenueError, "sqlite_snapshot_merge_failed"):
            merge_snapshot_db(self.target_db, self.source_db, json.loads(manifest_raw), self.symbols, DAY)
        with closing(sqlite3.connect(self.target_db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_month_revenue").fetchone()[0], 0)

    def test_corrupt_artifact_hash_is_rejected(self):
        out, _ = self._archive()
        with zipfile.ZipFile(out) as archive:
            db_raw, manifest_raw = archive.read("month_revenue.sqlite3"), archive.read("manifest.json")
        bad_manifest = json.loads(manifest_raw)
        bad_manifest["database_sha256"] = "0" * 64
        corrupted = io.BytesIO()
        with zipfile.ZipFile(corrupted, "w") as archive:
            archive.writestr("month_revenue.sqlite3", db_raw)
            archive.writestr("manifest.json", json.dumps(bad_manifest))
        with self.assertRaisesRegex(RevenueArtifactError, "artifact_database_hash_mismatch"):
            _extract(corrupted.getvalue(), self.root)

    def test_combined_daily_tick_isolates_module_failure_and_sends_one_flex(self):
        state = self.root / "maintenance.json"
        calls = {"chip": 0, "revenue": 0, "send": 0}
        now = datetime(2026, 12, 4, 21, 0, tzinfo=TPE)

        def chip():
            calls["chip"] += 1
            return {"f10_coverage": {"symbols": 12, "valid": {
                "concentration_1d": 11, "concentration_3d": 10, "concentration_5d": 9}}}

        def revenue():
            calls["revenue"] += 1
            if calls["revenue"] == 1:
                raise OSError("synthetic isolated failure")
            return {"symbols": 12, "updated": 10, "pending": 2, "target_period": TARGET}

        def send(card):
            calls["send"] += 1
            self.assertEqual(card["type"], "flex")
            serialized = json.dumps(card, ensure_ascii=False)
            self.assertIn("資料來源：FinMind", serialized)
            self.assertIn("籌碼集中度（SnowyOwl）", serialized)

        tick = lambda epoch: daily_tick(now, state_path=state,
            is_trading_day=lambda _: True, chip_update=chip,
            revenue_update=revenue, sender=send, clock=lambda: epoch)
        self.assertEqual(tick(1000), "module_retry")
        self.assertEqual(calls, {"chip": 1, "revenue": 1, "send": 0})
        self.assertEqual(tick(1000), "retry_wait")
        self.assertEqual(tick(1301), "reported")
        self.assertEqual(tick(1600), "already_finalized")
        self.assertEqual(calls, {"chip": 1, "revenue": 2, "send": 1})
        state_json = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(state_json["modules"]["chip"]["status"], "done")
        self.assertEqual(state_json["modules"]["revenue"]["status"], "done")

    def test_one_module_failure_does_not_block_other_or_combined_failure_report(self):
        state = self.root / "failure-state.json"
        calls = {"chip": 0, "revenue": 0, "send": 0}
        now = datetime(2026, 12, 4, 21, 0, tzinfo=TPE)

        def chip():
            calls["chip"] += 1
            raise RuntimeError("chip unavailable")

        def revenue():
            calls["revenue"] += 1
            return {"symbols": 2, "updated": 2, "pending": 0, "target_period": TARGET}

        def send(card):
            calls["send"] += 1
            self.assertIn("籌碼集中度（SnowyOwl）", json.dumps(card, ensure_ascii=False))
            self.assertIn("FinMind", json.dumps(card, ensure_ascii=False))

        epoch = [1000]
        result = ""
        for _ in range(3):
            result = daily_tick(now, state_path=state, is_trading_day=lambda _: True,
                chip_update=chip, revenue_update=revenue, sender=send, clock=lambda: epoch[0])
            if result == "module_retry":
                epoch[0] += 301
        self.assertEqual(result, "reported")
        self.assertEqual(calls, {"chip": 3, "revenue": 1, "send": 1})
        data = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(data["modules"]["chip"]["status"], "failed")
        self.assertEqual(data["modules"]["revenue"]["status"], "done")

    def test_flex_send_failure_is_terminal_and_holiday_still_checks_revenue(self):
        state = self.root / "report-failure.json"
        now = datetime(2026, 12, 4, 21, 0, tzinfo=TPE)
        result = daily_tick(now, state_path=state, is_trading_day=lambda _: True,
            chip_update=lambda: {"f10_coverage": {"symbols": 1, "valid": {}}},
            revenue_update=lambda: {"symbols": 1, "updated": 1, "pending": 0},
            sender=lambda _: False, clock=lambda: 100)
        self.assertEqual(result, "report_failed")
        self.assertEqual(daily_tick(now, state_path=state, is_trading_day=lambda _: True,
            chip_update=lambda: self.fail("must not rerun"), revenue_update=lambda: self.fail("must not rerun"),
            sender=lambda _: self.fail("must not resend"), clock=lambda: 500), "already_finalized")
        holiday = self.root / "holiday.json"
        self.assertEqual(daily_tick(now, state_path=holiday, is_trading_day=lambda _: False,
            chip_update=lambda: self.fail("holiday must not update"),
            revenue_update=lambda: {"symbols": 1, "updated": 1, "pending": 0,
                                    "target_period": TARGET, "source": "MOPS 官方開放資料"},
            sender=lambda card: self.assertIn("休市略過", json.dumps(card, ensure_ascii=False))),
            "reported")

    def test_calendar_lookup_failure_isolated_from_daily_revenue_observer(self):
        state = self.root / "calendar-failure.json"
        now = datetime(2026, 12, 4, 21, 0, tzinfo=TPE)
        clock = [1000]
        calls = {"calendar": 0}

        def broken_calendar(_):
            calls["calendar"] += 1
            raise OSError("calendar unavailable")

        revenue_calls = []
        result = daily_tick(now, state_path=state, is_trading_day=broken_calendar,
            chip_update=lambda: self.fail("unknown calendar must not fetch chip data"),
            revenue_update=lambda: revenue_calls.append("ran") or {
                "symbols": 1, "updated": 1, "pending": 0, "target_period": TARGET,
                "source": "MOPS 官方開放資料"},
            sender=lambda card: self.assertIn("日曆未確認", json.dumps(card, ensure_ascii=False)),
            clock=lambda: clock[0])
        self.assertEqual(result, "reported")
        self.assertEqual(calls["calendar"], 1)
        self.assertEqual(revenue_calls, ["ran"])
        self.assertEqual(daily_tick(now, state_path=state, is_trading_day=broken_calendar,
            chip_update=lambda: self.fail("terminal for the day"),
            revenue_update=lambda: self.fail("terminal for the day"),
            sender=lambda _: self.fail("terminal for the day"), clock=lambda: clock[0]), "already_finalized")

    def test_opt_in_worker_hook_defaults_disabled_and_does_not_touch_core(self):
        from research.monthly_maintenance_report_v1 import enabled_worker_tick
        self.assertEqual(enabled_worker_tick(datetime(2026, 12, 4, 21, 0, tzinfo=TPE),
                         worker_globals={}), "disabled")
        worker_path = Path(__file__).resolve().parents[1] / "production_worker_v2_shared_ws.py"
        source = worker_path.read_text(encoding="utf-8")
        self.assertIn('SNOWYOWL_MARKET_DATA_SYNC_ENABLED', source)
        self.assertIn('research.monthly_maintenance_report_v1', source)
        workflow_template = (Path(__file__).resolve().parents[1] / "research" / "workflows" /
                             "month-revenue-private-artifact-test-v1.yml.template")
        workflow = workflow_template.read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", workflow)
        self.assertNotIn("schedule:", workflow)
        daily_template = (Path(__file__).resolve().parents[1] / "research" / "workflows" /
                          "daily-financial-chip-maintenance-v1.yml.template")
        daily = daily_template.read_text(encoding="utf-8")
        self.assertIn("0 13 * * *", daily)
        self.assertIn("jobs:\n  revenue:", daily)
        self.assertIn("\n  chip:", daily)
        self.assertNotIn("needs: [revenue]", daily)
        self.assertIn("SYNTHETIC_ONLY", (Path(__file__).resolve().parents[1] /
                     "research" / "month_revenue_daily_v1.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
