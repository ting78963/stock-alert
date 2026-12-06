from __future__ import annotations

import json
import unittest
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from research.mops_month_revenue_v1 import (
    MopsRevenueError, archive_csv_url, compare_observations,
    enough_disk_for_merge, merge_market_month, normalize_period,
    parse_mops_csv, parse_open_data_snapshot, summarize_f10_market_coverage,
    update_from_open_data,
)
from research.month_revenue_artifact_v1 import RevenueArtifactError, _extract
from research.month_revenue_daily_v1 import merge_snapshot_db
from research.month_revenue_pilot_v1 import _create_schema
from research.mops_month_revenue_actions_v1 import produce
from research.f10_roster_publish_v1 import _symbols_sha256, build_roster_payload
from research.mops_month_revenue_latest_actions_v1 import produce as produce_latest


def fixture(period="115/11", *, amount="1,234", code="2330", date="1151117"):
    return (
        f"出表日期,{date}\n"
        "資料年月,公司代號,公司名稱,營業收入-當月營收,營業收入-上月營收,"
        "營業收入-去年當月營收,營業收入-上月比較增減(%),營業收入-去年同月增減(%)\n"
        f'{period},{code},台積電,"{amount}",1000,900,23.4,37.1\n'
    )


class MopsMonthRevenueTests(unittest.TestCase):
    def test_period_normalization_roc_and_gregorian(self):
        self.assertEqual(normalize_period("102/01"), "2013-01")
        self.assertEqual(normalize_period("11511"), "2026-11")
        self.assertEqual(normalize_period("2026-11"), "2026-11")

    def test_archive_url_requires_explicit_automation_approval(self):
        with self.assertRaisesRegex(MopsRevenueError, "not_confirmed"):
            archive_csv_url("sii", "2013-01")

    def test_archive_url_for_rocmapped_period(self):
        url = archive_csv_url("sii", "2013-01", permission_confirmed=True)
        self.assertEqual(url, "https://mopsov.twse.com.tw/nas/t21/sii/t21sc03_102_1.csv")

    def test_offline_parse_converts_thousand_ntd_and_keeps_indicators(self):
        parsed = parse_mops_csv(fixture().encode("cp950"), expected_period="2026-11",
                                symbols=["2330", "2317"], market="sii",
                                retrieved_on="2026-12-06", source_url="official-fixture")
        self.assertEqual(parsed["valid_count"], 1)
        row = parsed["rows"][0]
        self.assertEqual(row["revenue"], 1_234_000)
        self.assertEqual(row["provider_date"], "2026-12-01")
        self.assertEqual(row["yoy_pct"], 37.1)
        self.assertEqual(row["mom_pct"], 23.4)
        self.assertIsNone(row["months_high"])
        self.assertIsNone(row["first_observed_date"])

    def test_only_daily_new_period_sets_first_observed_date(self):
        parsed = parse_mops_csv(fixture().encode("cp950"), expected_period="2026-11",
                                symbols=["2330"], market="sii", retrieved_on="2026-12-06",
                                source_url="official-fixture", mark_first_observed=True)
        self.assertEqual(parsed["rows"][0]["first_observed_date"], "2026-12-06")

    def test_zero_and_negative_revenues_are_valid(self):
        for value in ("0", "-1,250"):
            parsed = parse_mops_csv(fixture(amount=value).encode("cp950"),
                                    expected_period="2026-11", symbols=["2330"],
                                    market="sii", retrieved_on="2026-12-06",
                                    source_url="fixture")
            self.assertEqual(parsed["valid_count"], 1)
        self.assertEqual(
            parse_mops_csv(fixture(amount="").encode("cp950"), expected_period="2026-11",
                            symbols=["2330"], market="sii", retrieved_on="2026-12-06",
                            source_url="fixture")["valid_count"], 0)

    def test_wrong_period_and_duplicate_identity_rejected(self):
        with self.assertRaisesRegex(MopsRevenueError, "period_mismatch"):
            parse_mops_csv(fixture(period="115/10").encode("cp950"),
                            expected_period="2026-11", symbols=["2330"], market="sii",
                            retrieved_on="2026-12-06", source_url="fixture")
        duplicate = fixture() + "115/11,2330,台積電,1234,1000,900,23.4,37.1\n"
        with self.assertRaisesRegex(MopsRevenueError, "duplicate_stock_period"):
            parse_mops_csv(duplicate.encode("cp950"), expected_period="2026-11",
                            symbols=["2330"], market="sii", retrieved_on="2026-12-06",
                            source_url="fixture")

    def test_observation_delta_separates_new_filing_and_correction(self):
        diff = compare_observations({"2330": 1000, "2317": 500},
                                    {"2330": 1000, "2317": 510, "2454": 800})
        self.assertEqual(diff["added"], ["2454"])
        self.assertEqual(diff["corrected"], ["2317"])
        self.assertEqual(diff["unchanged"], ["2330"])
        self.assertEqual(diff["removed"], [])

    def test_disk_gate_respects_reserve_plus_temp_growth(self):
        reserve = 150 * 1024 * 1024
        self.assertTrue(enough_disk_for_merge(reserve + 4096, estimated_growth_bytes=2048,
                                              staging_bytes=2048))
        self.assertFalse(enough_disk_for_merge(reserve + 4095, estimated_growth_bytes=2048,
                                               staging_bytes=2048))

    def test_sqlite_merge_is_atomic_and_preserves_first_observed_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "candidate.sqlite3"
            conn = sqlite3.connect(db_path)
            try:
                _create_schema(conn)
                conn.commit()
            finally:
                conn.close()
            csv = fixture().encode("cp950")
            parsed = parse_mops_csv(csv, expected_period="2026-11", symbols=["2330"],
                                    market="sii", retrieved_on="2026-12-06",
                                    source_url="fixture", mark_first_observed=True)
            with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 500 * 1024 * 1024
                result = merge_market_month(db_path, parsed, estimated_growth_bytes=0)
            self.assertEqual(result["status"], "PASS")
            conn = sqlite3.connect(db_path)
            try:
                first = conn.execute("SELECT revenue,provider_date,first_observed_date,source "
                                     "FROM stock_month_revenue WHERE stock_id='2330'").fetchone()
            finally:
                conn.close()
            self.assertEqual(first, (1234000.0, "2026-12-01", "2026-12-06", "MOPS_T21_SII"))

            corrected = parse_mops_csv(fixture(amount="1,300").encode("cp950"),
                                       expected_period="2026-11", symbols=["2330"],
                                       market="sii", retrieved_on="2026-12-07",
                                       source_url="fixture", mark_first_observed=True)
            with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 500 * 1024 * 1024
                merge_market_month(db_path, corrected, estimated_growth_bytes=0)
            conn = sqlite3.connect(db_path)
            try:
                updated = conn.execute("SELECT revenue,first_observed_date FROM stock_month_revenue "
                                       "WHERE stock_id='2330'").fetchone()
            finally:
                conn.close()
            self.assertEqual(updated, (1300000.0, "2026-12-06"))

    def test_current_open_data_captures_actual_month_and_prior_month_correction(self):
        parsed = parse_open_data_snapshot(fixture().encode("cp950"), symbols=["2330", "2317"],
                                          market="sii", retrieved_on="2026-12-06")
        self.assertEqual(parsed["period"], "2026-11")
        self.assertEqual(parsed["prior_period"], "2026-10")
        self.assertEqual(parsed["rows"][0]["source"], "MOPS_T21_SII_OPEN_DATA")
        self.assertEqual(parsed["prior_rows"][0]["revenue"], 1_000_000)
        self.assertIsNone(parsed["prior_rows"][0]["first_observed_date"])

    def test_f10_market_baseline_deduplicates_stock_ids(self):
        result = summarize_f10_market_coverage(
            ["1101", "2330", "2330"], ["2317", "2330"],
            ["1101", "2317", "2330", "9999"])
        self.assertEqual(result["market_unique"], 3)
        self.assertEqual(result["cross_market_overlap"], ["2330"])
        self.assertEqual(result["f10_covered"], 3)
        self.assertEqual(result["f10_missing"], ["9999"])
        self.assertEqual(result["f10_coverage_pct"], 75.0)

    def test_daily_open_data_failure_isolated_by_market(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "candidate.sqlite3"
            conn = sqlite3.connect(db_path)
            try:
                _create_schema(conn)
                conn.commit()
            finally:
                conn.close()
            def fetcher(url):
                if url.endswith("_O.csv"):
                    raise MopsRevenueError("open_data_transport_error")
                return fixture().encode("cp950")
            with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 500 * 1024 * 1024
                result = update_from_open_data(db_path, ["2330", "2317"],
                                               retrieved_on="2026-12-06", fetcher=fetcher)
            self.assertEqual(result["status"], "PARTIAL")
            self.assertEqual(result["markets"]["sii"]["status"], "PASS")
            self.assertEqual(result["markets"]["otc"]["status"], "FAIL")
            conn = sqlite3.connect(db_path)
            try:
                rows = conn.execute("SELECT revenue_year,revenue_month,first_observed_date,source "
                                    "FROM stock_month_revenue WHERE stock_id='2330' "
                                    "ORDER BY revenue_year,revenue_month").fetchall()
            finally:
                conn.close()
            self.assertEqual(rows, [(2026, 10, None, "MOPS_T21_SII_OPEN_DATA"),
                                    (2026, 11, "2026-12-06", "MOPS_T21_SII_OPEN_DATA")])

    def test_empty_database_initializes_schema_before_feed_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "empty.sqlite3"
            db_path.touch()  # reproduce the zero-byte database from the Actions job
            with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 500 * 1024 * 1024
                result = update_from_open_data(
                    db_path, ["2330", "2317"], retrieved_on="2026-12-06",
                    fetcher=lambda _url: fixture().encode("cp950"),
                )
            self.assertEqual(result["status"], "PASS")
            with closing(sqlite3.connect(db_path)) as conn:
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                stored = conn.execute(
                    "SELECT COUNT(*) FROM stock_month_revenue WHERE stock_id='2330'"
                ).fetchone()[0]
            self.assertIn("stock_month_revenue", tables)
            self.assertEqual(stored, 2)  # current and preceding month

    def test_latest_actions_reports_sanitized_independent_feed_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / "empty.sqlite3"
            history.touch()
            f10 = root / "f10.sqlite3"
            with closing(sqlite3.connect(f10)) as conn:
                conn.execute("CREATE TABLE member(symbol TEXT PRIMARY KEY)")
                conn.executemany("INSERT INTO member VALUES(?)", [("2317",), ("2330",)])
                conn.commit()
            roster = root / "roster.json"
            roster.write_text(json.dumps(build_roster_payload(f10, "2026-12-06")),
                              encoding="utf-8")
            output = root / "latest.json"

            def fetcher(url):
                if url.endswith("_O.csv"):
                    raise MopsRevenueError("open_data_transport_error")
                return fixture().encode("cp950")

            with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 500 * 1024 * 1024
                with self.assertRaises(MopsRevenueError) as caught:
                    produce_latest(history, roster, output, "2026-12-06", fetcher=fetcher)
            self.assertEqual(caught.exception.args[0],
                             "official_feed_incomplete_no_result_published")
            self.assertEqual(caught.exception.source_diagnostics, {
                "sii": {"status": "PASS"},
                "otc": {"status": "FAIL", "reason": "open_data_transport_error"},
            })
            self.assertFalse(output.exists())

    def test_open_data_observation_records_new_filings_and_corrections(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "candidate.sqlite3"
            with sqlite3.connect(db_path) as conn:
                _create_schema(conn)
                conn.commit()
            payloads = [fixture(amount="1,234").encode("cp950"),
                        fixture(amount="1,235").encode("cp950")]
            symbols = ["2317", "2330"]
            for day, body in (("2026-12-06", payloads[0]),
                              ("2026-12-06", payloads[0]),
                              ("2026-12-07", payloads[1])):
                with patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                    disk.return_value.free = 500 * 1024 * 1024
                    result = update_from_open_data(
                        db_path, symbols, retrieved_on=day,
                        fetcher=lambda url, body=body: (fixture(code="2317").encode("cp950")
                                                        if url.endswith("_O.csv") else body))
                self.assertEqual(result["status"], "PASS")
            with closing(sqlite3.connect(db_path)) as conn:
                rows = conn.execute("SELECT retrieved_on,new_filing_count,correction_count "
                                    "FROM mops_daily_observation WHERE market='sii' "
                                    "ORDER BY retrieved_on").fetchall()
                final_revenue = conn.execute("SELECT revenue FROM stock_month_revenue "
                                             "WHERE stock_id='2330' AND revenue_year=2026 "
                                             "AND revenue_month=11").fetchone()[0]
            self.assertEqual(rows, [("2026-12-06", 1, 0), ("2026-12-07", 0, 1)])
            self.assertEqual(final_revenue, 1_235_000)

    def test_actions_producer_creates_existing_format_private_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "stage.sqlite3"
            conn = sqlite3.connect(db_path)
            try:
                _create_schema(conn)
                conn.commit()
            finally:
                conn.close()
            symbols = ["2317", "2330"]
            roster_path = root / "f10_roster.json"
            roster_path.write_text(json.dumps({
                "data_date": "2026-12-04", "symbols": symbols,
                "symbols_sha256": _symbols_sha256(symbols),
            }), encoding="utf-8")
            artifact_path = root / "snapshot.zip"
            with patch("research.mops_month_revenue_actions_v1.restore_latest_staging_db",
                       side_effect=RevenueArtifactError("no_prior_artifact_found")), \
                 patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 500 * 1024 * 1024
                result = produce(db_path, roster_path, artifact_path, "2026-12-06",
                                 repo="owner/private", prior_artifact="prior", token="test",
                                 fetcher=lambda _url: fixture().encode("cp950"))
            self.assertEqual(result["status"], "PASS")
            self.assertEqual(result["manifest"]["source"], "MOPS_T21_OPEN_DATA")
            self.assertEqual(result["manifest"]["target_period"], "2026-11")
            self.assertTrue(artifact_path.is_file())

    def test_actions_producer_bootstraps_official_current_feed_only_when_no_prior_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            symbols = ["2317", "2330"]
            roster = root / "roster.json"
            roster.write_text(json.dumps({
                "data_date": "2026-12-04", "symbols": symbols,
                "symbols_sha256": _symbols_sha256(symbols),
            }), encoding="utf-8")
            responses = {
                "_L.csv": fixture(code="2330").encode("cp950"),
                "_O.csv": fixture(code="2317").encode("cp950"),
            }

            def no_snapshot(*_args, **_kwargs):
                raise RevenueArtifactError("no_prior_artifact_found")

            db_path = root / "stage.sqlite3"
            archive_path = root / "snapshot.zip"
            with patch("research.mops_month_revenue_actions_v1.restore_latest_staging_db",
                       side_effect=no_snapshot), \
                 patch("research.mops_month_revenue_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 500 * 1024 * 1024
                result = produce(db_path, roster, archive_path, "2026-12-06",
                                 repo="owner/private", prior_artifact="revenue", token="test",
                                 fetcher=lambda url: responses[url[-6:]])
            self.assertEqual(result["status"], "PASS")
            self.assertEqual(result["manifest"]["source"], "MOPS_T21_OPEN_DATA")
            self.assertEqual(result["manifest"]["target_period"], "2026-11")
            self.assertEqual(result["manifest"]["updated_count"], 2)
            extract_dir = root / "extract"
            extract_dir.mkdir()
            extracted, manifest = _extract(archive_path.read_bytes(), extract_dir)
            self.assertEqual(manifest["source"], "MOPS_T21_OPEN_DATA")
            with closing(sqlite3.connect(extracted)) as conn:
                stored = conn.execute("SELECT COUNT(DISTINCT stock_id) FROM stock_month_revenue").fetchone()[0]
            self.assertEqual(stored, 2)
            target = root / "render-target.sqlite3"
            with closing(sqlite3.connect(target)) as conn:
                _create_schema(conn)
                conn.commit()
            with patch("research.month_revenue_daily_v1.shutil.disk_usage") as disk:
                disk.return_value.free = 500 * 1024 * 1024
                merged = merge_snapshot_db(target, extracted, manifest, symbols, "2026-12-06")
            self.assertEqual(merged["observation_rows"], 2)
            with closing(sqlite3.connect(target)) as conn:
                observations = conn.execute(
                    "SELECT market,status,new_filing_count FROM mops_daily_observation "
                    "ORDER BY market").fetchall()
            self.assertEqual(observations, [("otc", "PASS", 1), ("sii", "PASS", 1)])


if __name__ == "__main__":
    unittest.main()
