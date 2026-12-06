from __future__ import annotations

from contextlib import closing
from datetime import date
import json
import sqlite3
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path

from research.latest_market_data_v1 import (
    LatestDataError, REVENUE_TABLE, build_revenue_latest, sync_revenue_latest,
)
from research.snowyowl_chip_history_v1 import persist_and_project
from research.snowyowl_chip_sync_v1 import ChipSyncError, sync_latest, validate_latest_package
from research.snowyowl_chip_artifact_transport_v1 import peak_rss_bytes
from research.market_data_session_gate_v1 import SessionCalendarError, is_trading_day
from research.f10_roster_publish_v1 import build_roster_payload
from research.month_revenue_pilot_v1 import _create_schema
from research.mops_month_revenue_latest_actions_v1 import produce as produce_mops_latest
from research.mops_month_revenue_v1 import OPEN_DATA_URLS


def _history_db(path: Path, symbols: list[str], periods: list[tuple[int, int, int, str | None]]) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""CREATE TABLE stock_month_revenue(
          stock_id TEXT NOT NULL,revenue_year INTEGER NOT NULL,revenue_month INTEGER NOT NULL,
          provider_date TEXT NOT NULL,revenue REAL NOT NULL,yoy_pct REAL NULL,mom_pct REAL NULL,
          months_high INTEGER NULL,create_time TEXT NULL,first_observed_date TEXT NULL,
          source TEXT NOT NULL,PRIMARY KEY(stock_id,revenue_year,revenue_month))""")
        for sid in symbols:
            for year, month, value, first in periods:
                conn.execute("INSERT INTO stock_month_revenue VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             (sid, year, month, f"{year + (month == 12):04d}-{1 if month == 12 else month + 1:02d}-01",
                              value, 5.0, 2.0, 1, None, first, "MOPS_T21_SII_OPEN_DATA"))
        conn.commit()


class LatestMarketDataTests(unittest.TestCase):
    def test_actions_projects_one_current_row_per_f10_and_keeps_incomplete_history_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite3"
            _history_db(path, ["1101", "2330"], [(2026, 10, 100.0, None),
                                                   (2026, 11, 110.0, "2026-12-05")])
            payload = build_revenue_latest(path, ["1101", "2330", "2317"], "2026-12-06")
            self.assertEqual(payload["f10_symbol_count"], 3)
            self.assertEqual(len(payload["rows"]), 3)
            row = {item["stock_id"]: item for item in payload["rows"]}["2330"]
            self.assertEqual(row["revenue_period"], "2026-11")
            self.assertEqual(row["day_n"], 2)
            self.assertIsNone(row["high_since_2013"])
            self.assertIsNone({item["stock_id"]: item for item in payload["rows"]}["2317"]["revenue"])

    def test_high_since_2013_requires_contiguous_history_and_uses_2013_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite3"
            _history_db(path, ["2330"], [(2013, 1, 10.0, None), (2013, 2, 12.0, None)])
            complete = build_revenue_latest(path, ["2330"], "2013-03-01")
            self.assertIs(complete["rows"][0]["high_since_2013"], True)
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("DELETE FROM stock_month_revenue WHERE revenue_month=1")
                conn.commit()
            gap = build_revenue_latest(path, ["2330"], "2013-03-01")
            self.assertIsNone(gap["rows"][0]["high_since_2013"])

    def test_render_latest_table_is_exact_f10_one_row_per_symbol_and_day_change_resets_day_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / "history.sqlite3"
            target = root / "render.sqlite3"
            _history_db(history, ["2330"], [(2026, 11, 110.0, "2026-12-05")])
            with closing(sqlite3.connect(target)) as conn:
                conn.execute("CREATE TABLE chip_concentration_latest(stock_id TEXT PRIMARY KEY NOT NULL,"
                             "trade_date TEXT NOT NULL,concentration_1d REAL NULL,"
                             "concentration_3d REAL NULL,concentration_5d REAL NULL)")
                conn.execute("INSERT INTO chip_concentration_latest VALUES('2330','2026-12-05',1,2,3)")
                conn.commit()
            symbols = ["2330", "2317"]
            first = build_revenue_latest(history, symbols, "2026-12-06")
            self.assertEqual(sync_revenue_latest(target, first, "2026-12-06", symbols)["rows_written"], 2)
            current = build_revenue_latest(history, symbols, "2026-12-07")
            sync_revenue_latest(target, current, "2026-12-07", symbols)
            with closing(sqlite3.connect(target)) as conn:
                revenue_rows = conn.execute(f"SELECT COUNT(*) FROM {REVENUE_TABLE}").fetchone()[0]
                chip_rows = conn.execute("SELECT COUNT(*) FROM chip_concentration_latest").fetchone()[0]
                day_n = conn.execute(f"SELECT day_n FROM {REVENUE_TABLE} WHERE stock_id='2330'").fetchone()[0]
                columns = [r[1] for r in conn.execute(f"PRAGMA table_info({REVENUE_TABLE})")]
            self.assertEqual((revenue_rows, chip_rows), (2, 1))
            self.assertEqual(day_n, 3)
            self.assertEqual(columns[0], "stock_id")
            self.assertNotIn("provider_date", columns)

    def test_stale_or_corrupt_revenue_package_does_not_partially_replace_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / "history.sqlite3"
            target = root / "render.sqlite3"
            _history_db(history, ["2330"], [(2026, 11, 110.0, "2026-12-05")])
            with closing(sqlite3.connect(target)) as conn:
                conn.execute("CREATE TABLE sentinel(value TEXT)")
                conn.execute("INSERT INTO sentinel VALUES('stable')")
                conn.commit()
            symbols = ["2330"]
            good = build_revenue_latest(history, symbols, "2026-12-06")
            sync_revenue_latest(target, good, "2026-12-06", symbols)
            bad = dict(good)
            bad["rows"] = [dict(good["rows"][0], revenue=999)]
            with self.assertRaises(LatestDataError):
                sync_revenue_latest(target, bad, "2026-12-06", symbols)
            older = build_revenue_latest(history, symbols, "2026-12-05")
            with self.assertRaises(LatestDataError):
                sync_revenue_latest(target, older, "2026-12-05", symbols)
            with closing(sqlite3.connect(target)) as conn:
                value = conn.execute(f"SELECT revenue FROM {REVENUE_TABLE}").fetchone()[0]
                sentinel = conn.execute("SELECT value FROM sentinel").fetchone()[0]
            self.assertEqual(value, 110.0)
            self.assertEqual(sentinel, "stable")

    def test_concentration_history_is_private_history_but_render_adapter_stays_latest_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / "private-chip-history.sqlite3"
            render = root / "render.sqlite3"
            symbols = ["2330", "2317"]
            with closing(sqlite3.connect(render)) as conn:
                conn.execute("CREATE TABLE sentinel(value TEXT)")
                conn.commit()
            for day in ("2026-12-04", "2026-12-07"):
                provider = {"schema": "snowyowl_chip_snapshot_v1", "data_class": "PROVIDER_SNAPSHOT",
                            "trade_date": day, "source_symbol_count": 2,
                            "rows": [{"stock_id": sid, "trade_date": day,
                                      "concentration_1d": 1.0, "concentration_3d": None,
                                      "concentration_5d": -2.0} for sid in symbols]}
                latest = persist_and_project(history, provider, day, symbols)["payload"]
                sync_latest(render, latest, day, symbols)
            with closing(sqlite3.connect(history)) as conn:
                history_rows = conn.execute("SELECT COUNT(*) FROM chip_concentration_history").fetchone()[0]
            with closing(sqlite3.connect(render)) as conn:
                render_rows = conn.execute("SELECT COUNT(*) FROM chip_concentration_latest").fetchone()[0]
                dates = conn.execute("SELECT DISTINCT trade_date FROM chip_concentration_latest").fetchall()
            self.assertEqual(history_rows, 4)
            self.assertEqual(render_rows, 2)
            self.assertEqual(dates, [("2026-12-07",)])

    def test_render_chip_latest_package_checks_f10_and_rows_digests_before_sqlite_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            symbols = ["1101", "2330"]
            day = "2026-12-07"
            provider = {"schema": "snowyowl_chip_snapshot_v1", "data_class": "PROVIDER_SNAPSHOT",
                        "trade_date": day, "source_symbol_count": len(symbols),
                        "rows": [{"stock_id": sid, "trade_date": day,
                                  "concentration_1d": -1.0, "concentration_3d": 0.0,
                                  "concentration_5d": 2.0} for sid in symbols]}
            payload = persist_and_project(root / "history.sqlite3", provider, day, symbols)["payload"]
            _, rows = validate_latest_package(payload, day, symbols)
            self.assertEqual(len(rows), 2)
            target = root / "render.sqlite3"
            with closing(sqlite3.connect(target)) as conn:
                conn.execute("CREATE TABLE chip_concentration_latest(stock_id TEXT PRIMARY KEY NOT NULL,"
                             "trade_date TEXT NOT NULL,concentration_1d REAL NULL,"
                             "concentration_3d REAL NULL,concentration_5d REAL NULL)")
                conn.execute("INSERT INTO chip_concentration_latest VALUES('1101','2026-12-04',9,9,9)")
                conn.commit()
            for key, value, expected_error in (
                ("f10_symbols_sha256", "0" * 64, "f10_symbol_hash_mismatch"),
                ("rows_sha256", "0" * 64, "provider_rows_hash_mismatch"),
            ):
                corrupted = dict(payload, **{key: value})
                with self.assertRaises(ChipSyncError) as caught:
                    validate_latest_package(corrupted, day, symbols)
                self.assertEqual(caught.exception.args[0], expected_error)
            with closing(sqlite3.connect(target)) as conn:
                unchanged = conn.execute("SELECT trade_date,concentration_1d FROM chip_concentration_latest").fetchone()
            self.assertEqual(unchanged, ("2026-12-04", 9.0))

    def test_concentration_calendar_closes_holidays_and_fails_closed_on_unknown_year(self):
        self.assertFalse(is_trading_day(date(2026, 12, 5), fetcher=lambda: self.fail("weekend fetched")))
        year_rows = [{"Date": "2026/12/25", "Name": "行憲紀念日"},
                     {"Date": "2026/01/01", "Name": "元旦"}]
        self.assertFalse(is_trading_day(date(2026, 12, 25), fetcher=lambda: year_rows))
        self.assertTrue(is_trading_day(date(2026, 12, 7), fetcher=lambda: year_rows))
        with self.assertRaises(SessionCalendarError):
            is_trading_day(date(2026, 12, 7), fetcher=lambda: [{"Date": "2025/01/01", "Name": "holiday"}])

    def test_research_workflow_keeps_durable_histories_separate_from_latest_artifacts(self):
        workflow = (Path(__file__).resolve().parents[1] / "research" / "workflows" /
                    "daily-financial-chip-maintenance-v1.yml.template").read_text(encoding="utf-8")
        self.assertIn("0 13 * * *", workflow)
        self.assertIn("ref: market-data/revenue", workflow)
        self.assertIn("ref: market-data/chip", workflow)
        self.assertIn("month_revenue_history.sqlite3", workflow)
        self.assertIn("chip_concentration_history.sqlite3", workflow)
        self.assertIn("month_revenue_latest.json", workflow)
        self.assertIn("chip_concentration_latest.json", workflow)
        self.assertIn("retention-days: 1", workflow)
        self.assertNotIn("needs: [revenue]", workflow)
        self.assertIn("mops_month_revenue_latest_actions_v1", workflow)
        self.assertIn("market_data_session_gate_v1", workflow)
        self.assertIn("name: chip-concentration-latest-v1", workflow)
        worker_adapter = (Path(__file__).resolve().parents[1] / "research" /
                          "monthly_maintenance_report_v1.py").read_text(encoding="utf-8")
        self.assertIn('SNOWYOWL_ARTIFACT_NAME", "chip-concentration-latest-v1"', worker_adapter)
        self.assertIn('MONTH_REVENUE_ARTIFACT_NAME", "month-revenue-latest-v1"', worker_adapter)

    def test_mops_actions_producer_persists_history_but_publishes_latest_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / "private-history.sqlite3"
            with closing(sqlite3.connect(history)) as conn:
                _create_schema(conn)
                conn.commit()
            f10 = root / "f10.sqlite3"
            with closing(sqlite3.connect(f10)) as conn:
                conn.execute("CREATE TABLE member(symbol TEXT PRIMARY KEY)")
                conn.executemany("INSERT INTO member VALUES(?)", [("2317",), ("2330",)])
                conn.commit()
            roster = root / "f10_roster.json"
            roster.write_text(json.dumps(build_roster_payload(f10, "2026-12-06")), encoding="utf-8")
            output = root / "month_revenue_latest.json"

            def fetcher(url):
                symbol = "2317" if url == OPEN_DATA_URLS["otc"] else "2330"
                amount = "2,000" if symbol == "2317" else "1,234"
                return ("出表日期,1151206\n"
                        "資料年月,公司代號,公司名稱,營業收入-當月營收,營業收入-上月營收,"
                        "營業收入-去年當月營收,營業收入-上月比較增減(%),營業收入-去年同月增減(%)\n"
                        f'115/11,{symbol},fixture,"{amount}",1000,900,23.4,37.1\n').encode("cp950")

            result = produce_mops_latest(history, roster, output, "2026-12-06", fetcher=fetcher)
            package = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual((result["status"], result["rows"]), ("PASS", 2))
            self.assertEqual(len(package["rows"]), 2)
            self.assertEqual({row["source"] for row in package["rows"]},
                             {"MOPS_T21_SII_OPEN_DATA", "MOPS_T21_OTC_OPEN_DATA"})
            self.assertEqual(package["data_updated_date"], "2026-12-06")
            with closing(sqlite3.connect(history)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_month_revenue").fetchone()[0], 4)
            self.assertNotEqual(history.name, output.name)

    def test_1447_symbol_synthetic_scale_package_and_sqlite_footprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history, render = root / "history.sqlite3", root / "render.sqlite3"
            symbols = [f"{1000 + i:04d}" for i in range(1447)]
            _history_db(history, symbols, [(2026, 11, 1_000_000, "2026-12-05")])
            with closing(sqlite3.connect(render)) as conn:
                conn.execute("CREATE TABLE chip_concentration_latest(stock_id TEXT PRIMARY KEY NOT NULL,"
                             "trade_date TEXT NOT NULL,concentration_1d REAL NULL,"
                             "concentration_3d REAL NULL,concentration_5d REAL NULL)")
                conn.commit()
            tracemalloc.start()
            started = time.perf_counter()
            provider = {"schema": "snowyowl_chip_snapshot_v1", "data_class": "PROVIDER_SNAPSHOT",
                        "trade_date": "2026-12-06", "source_symbol_count": len(symbols),
                        "rows": [{"stock_id": sid, "trade_date": "2026-12-06",
                                  "concentration_1d": -7.75, "concentration_3d": 3.75,
                                  "concentration_5d": 5.59} for sid in symbols]}
            chip_history = persist_and_project(root / "chip-history.sqlite3", provider,
                                               "2026-12-06", symbols)
            chip_bytes = len(json.dumps(chip_history["payload"], separators=(",", ":"),
                                        allow_nan=False).encode())
            sync_latest(render, chip_history["payload"], "2026-12-06", symbols)
            payload = build_revenue_latest(history, symbols, "2026-12-06")
            package_bytes = len(json.dumps(payload, separators=(",", ":"), allow_nan=False).encode())
            sync_revenue_latest(render, payload, "2026-12-06", symbols)
            with closing(sqlite3.connect(render)) as conn:
                revenue_rows = conn.execute(f"SELECT COUNT(*) FROM {REVENUE_TABLE}").fetchone()[0]
                chip_rows = conn.execute("SELECT COUNT(*) FROM chip_concentration_latest").fetchone()[0]
            elapsed = time.perf_counter() - started
            _, python_heap_peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            database_bytes = render.stat().st_size
            self.assertEqual((revenue_rows, chip_rows), (1447, 1447))
            self.assertLess(package_bytes + chip_bytes, 4 * 1024 * 1024)
            self.assertLess(database_bytes, 10 * 1024 * 1024)
            self.assertLess(elapsed, 5)
            rss_peak = peak_rss_bytes()
            print(f"SYNTHETIC_1447 revenue_package_bytes={package_bytes} "
                  f"chip_package_bytes={chip_bytes} sqlite_bytes={database_bytes} "
                  f"elapsed_seconds={elapsed:.4f} python_heap_peak_bytes={python_heap_peak} "
                  f"process_peak_rss_bytes={rss_peak if rss_peak is not None else 'NA'}")


if __name__ == "__main__":
    unittest.main()
