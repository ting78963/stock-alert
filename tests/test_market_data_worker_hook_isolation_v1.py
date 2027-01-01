from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from research.monthly_maintenance_report_v1 import enabled_worker_tick, _last_valid_date
from research import snowyowl_chip_sync_v1 as chip_sync

TPE = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 7, 21, 0, tzinfo=TPE)


class MarketDataWorkerHookIsolationTests(unittest.TestCase):
    def _run_hook(self, chip_pull, revenue_pull, *, token=None):
        with tempfile.TemporaryDirectory(prefix="market-data-hook-") as temp:
            calls = {"chip": 0, "revenue": 0, "line": 0}

            def chip(*args, **kwargs):
                calls["chip"] += 1
                return chip_pull(*args, **kwargs)

            def revenue(*args, **kwargs):
                calls["revenue"] += 1
                return revenue_pull(*args, **kwargs)

            chip_module = types.ModuleType("research.snowyowl_chip_artifact_transport_v1")
            chip_module.pull_latest_chip_artifact_and_sync = chip
            revenue_module = types.ModuleType("research.latest_market_data_v1")
            revenue_module.pull_latest_revenue_artifact_and_sync = revenue
            report_module = types.ModuleType("research.snowyowl_chip_daily_v1")
            report_module.send_flex = lambda *args, **kwargs: calls.__setitem__(
                "line", calls["line"] + 1
            ) or True

            modules = {
                "research.snowyowl_chip_artifact_transport_v1": chip_module,
                "research.latest_market_data_v1": revenue_module,
                "research.snowyowl_chip_daily_v1": report_module,
            }
            with patch.dict(sys.modules, modules), patch.dict(
                os.environ, {"SNOWYOWL_MARKET_DATA_SYNC_ENABLED": "1"}, clear=False
            ), patch("research.monthly_maintenance_report_v1.coordinate_upstream",
                     return_value={"ready": {"chip", "revenue"}, "waiting": False,
                                   "reason": "mock_ready"}):
                if token is None:
                    os.environ.pop("SNOWYOWL_GITHUB_TOKEN", None)
                else:
                    os.environ["SNOWYOWL_GITHUB_TOKEN"] = token
                result = enabled_worker_tick(
                    NOW,
                    worker_globals={
                        "STATE_ROOT": Path(temp),
                        "is_scheduled_open": lambda day: True,
                    },
                )

            state_path = Path(temp) / "daily_maintenance_state" / "market_data_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            return result, state, calls

    def test_missing_token_is_recorded_as_bounded_isolated_failure(self):
        def must_not_call(*args, **kwargs):
            raise AssertionError("network adapter must not run without token")

        result, state, calls = self._run_hook(must_not_call, must_not_call)

        self.assertEqual(result, "module_retry")
        self.assertEqual(state["modules"]["chip"]["status"], "pending")
        self.assertEqual(state["modules"]["revenue"]["status"], "pending")
        self.assertEqual(state["modules"]["chip"]["attempts"], 1)
        self.assertEqual(state["modules"]["revenue"]["attempts"], 1)
        self.assertEqual(calls, {"chip": 0, "revenue": 0, "line": 0})

    def test_chip_failure_does_not_block_revenue_update(self):
        def fail(*args, **kwargs):
            raise RuntimeError("synthetic isolated failure")

        result, state, calls = self._run_hook(
            fail, lambda *args, **kwargs: {"status": "PASS"}, token="test-only"
        )

        self.assertEqual(result, "module_retry")
        self.assertEqual(state["modules"]["chip"]["status"], "pending")
        self.assertEqual(state["modules"]["revenue"]["status"], "done")
        self.assertEqual(calls, {"chip": 1, "revenue": 1, "line": 0})

    def test_revenue_failure_does_not_block_chip_update(self):
        def fail(*args, **kwargs):
            raise RuntimeError("synthetic isolated failure")

        result, state, calls = self._run_hook(
            lambda *args, **kwargs: {"status": "PASS"}, fail, token="test-only"
        )

        self.assertEqual(result, "module_retry")
        self.assertEqual(state["modules"]["chip"]["status"], "done")
        self.assertEqual(state["modules"]["revenue"]["status"], "pending")
        self.assertEqual(calls, {"chip": 1, "revenue": 1, "line": 0})


class MarketDataResourceLifetimeTests(unittest.TestCase):
    def test_three_day_off_window_ticks_do_not_read_or_run_maintenance(self):
        # Jan 1 holiday + Saturday + Sunday: all pre-21:00 minute ticks.
        start = datetime(2027, 1, 1, tzinfo=TPE)
        with patch.dict(os.environ, {"SNOWYOWL_MARKET_DATA_SYNC_ENABLED": "1"}), \
             patch.object(chip_sync, "load_f10_symbols",
                          side_effect=AssertionError("not due: F10 must not be opened")) as reader, \
             patch("research.monthly_maintenance_report_v1.daily_tick", return_value="not_due") as tick, \
             patch("sqlite3.connect",
                   side_effect=AssertionError("not due: SQLite must not be opened")) as connect:
            for day in range(3):
                for minute in range(21 * 60):
                    self.assertEqual(enabled_worker_tick(
                        start + timedelta(days=day, minutes=minute),
                        worker_globals={"STATE_ROOT": Path("/unused"),
                                        "is_scheduled_open": lambda day: False}), "not_due")
            self.assertEqual(reader.call_count, 0)
            self.assertEqual(tick.call_count, 0)
            self.assertEqual(connect.call_count, 0)

    def test_time_gate_honors_timezone_disabled_and_unconfigured(self):
        with patch.dict(os.environ, {"SNOWYOWL_MARKET_DATA_SYNC_ENABLED": "1"}):
            self.assertEqual(enabled_worker_tick(
                datetime(2027, 1, 1, 12, 59, tzinfo=timezone.utc),
                worker_globals={}), "not_due")
            self.assertEqual(enabled_worker_tick(
                datetime(2027, 1, 1, 20, 59), worker_globals={}),
                "timezone_unknown")
            self.assertEqual(enabled_worker_tick(NOW), "unconfigured")
        with patch.dict(os.environ, {"SNOWYOWL_MARKET_DATA_SYNC_ENABLED": "0"}):
            self.assertEqual(enabled_worker_tick(NOW, worker_globals={}), "disabled")

    def test_21_hour_weekend_still_runs_existing_revenue_maintenance(self):
        # Revenue announcements may arrive on non-trading days.
        now = datetime(2027, 1, 2, 21, 0, tzinfo=TPE)
        with patch.dict(os.environ, {"SNOWYOWL_MARKET_DATA_SYNC_ENABLED": "1"}), \
             patch.object(chip_sync, "load_f10_symbols", return_value=["2330"]) as reader, \
             patch("research.monthly_maintenance_report_v1.daily_tick",
                   return_value="sentinel") as tick:
            self.assertEqual(enabled_worker_tick(now, worker_globals={
                "STATE_ROOT": Path("/unused"), "is_scheduled_open": lambda day: False}),
                "sentinel")
            reader.assert_called_once()
            tick.assert_called_once()
            self.assertEqual(tick.call_args.args[0], now)
            self.assertEqual(tick.call_args.kwargs["target_count"], 1)

    def test_reads_release_every_connection_without_gc_even_on_error(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "f10.sqlite3"
            broken = Path(temp) / "broken.sqlite3"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE member(symbol TEXT PRIMARY KEY)")
                symbols = [str(i) for i in range(1000, 2447)]
                conn.executemany("INSERT INTO member VALUES (?)", [(s,) for s in symbols])
                conn.execute("CREATE TABLE chip_concentration_latest("
                             "stock_id TEXT, trade_date TEXT, concentration_1d REAL,"
                             "concentration_3d REAL, concentration_5d REAL)")
                conn.execute("INSERT INTO chip_concentration_latest VALUES "
                             "('2330','2026-12-31',1.0,2.0,3.0)")
                conn.commit()
            with closing(sqlite3.connect(broken)) as conn:
                conn.execute("CREATE TABLE unrelated(value TEXT)")
                conn.commit()

            real_connect = sqlite3.connect
            connections = []

            def track(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                connections.append(conn)
                return conn

            def assert_closed():
                # Keep a reference to the connection, so garbage collection cannot
                # conceal incorrect implicit lifetime behavior.
                with self.assertRaises(sqlite3.ProgrammingError):
                    connections[-1].execute("SELECT 1")
                connections.pop()

            with patch("sqlite3.connect", side_effect=track):
                for _ in range(600):
                    self.assertEqual(chip_sync.load_f10_symbols(db), symbols)
                    assert_closed()
                row = chip_sync.read_latest_for_day(db, "2330", "2026-12-31")
                self.assertEqual(row["concentration_5d"], 3.0)
                assert_closed()
                self.assertIsNone(chip_sync.read_latest_for_day(db, "2330", "2027-01-01"))
                assert_closed()
                self.assertEqual(_last_valid_date(str(db), "chip"), "2026-12-31")
                assert_closed()
                with self.assertRaises(chip_sync.ChipSyncError):
                    chip_sync.load_f10_symbols(broken)
                assert_closed()
                self.assertIsNone(chip_sync.read_latest_for_day(broken, "2330", "2027-01-01"))
                assert_closed()
                self.assertIsNone(_last_valid_date(str(broken), "chip"))
                assert_closed()
            self.assertEqual(connections, [])


if __name__ == "__main__":
    unittest.main()
