from __future__ import annotations

import unittest
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from research.mops_month_revenue_v1 import (
    MopsRevenueError, archive_csv_url, compare_observations,
    enough_disk_for_merge, merge_market_month, normalize_period, parse_mops_csv,
)
from research.month_revenue_pilot_v1 import _create_schema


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


if __name__ == "__main__":
    unittest.main()
