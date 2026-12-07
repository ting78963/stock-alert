import sqlite3
import tempfile
import unittest
from pathlib import Path

from research.snowyowl_chip_sync_v1 import (
    COLUMNS,
    ChipSyncError,
    decode_transport_payload,
    encode_transport_payload,
    payload_from_matrices,
    sync_latest,
    validate_payload,
)


class TinyMatrix:
    def __init__(self, index, columns, rows):
        self.index = index
        self.columns = columns
        self.iloc = _ILoc(columns, rows)


class _ILoc:
    def __init__(self, columns, rows):
        self.columns = columns
        self.rows = rows

    def __getitem__(self, index):
        row_index, column_index = index
        return self.rows[row_index][column_index]


class SnowyOwlChipSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "existing.sqlite3"
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE existing_marker(value TEXT)")
        self.symbols = ["2330", "2317"]
        self.payload = {
            "schema": "snowyowl_chip_snapshot_v1",
            "trade_date": "2026-12-04",
            "rows": [
                {"stock_id": "2330", "trade_date": "2026-12-04",
                 "concentration_1d": -7.74, "concentration_3d": 3.70,
                 "concentration_5d": 5.50},
                {"stock_id": "2317", "trade_date": "2026-12-04",
                 "concentration_1d": None, "concentration_3d": 0,
                 "concentration_5d": 1.25},
            ],
        }

    def tearDown(self):
        self.temp.cleanup()

    def test_synthetic_transport_encode_decode_preserves_values(self):
        self.assertEqual(decode_transport_payload(encode_transport_payload(self.payload)), self.payload)

    def test_exact_universe_and_date_are_required(self):
        day, rows = validate_payload(self.payload, "2026-12-04", self.symbols)
        self.assertEqual(day, "2026-12-04")
        self.assertEqual(len(rows), 2)
        with self.assertRaisesRegex(ChipSyncError, "symbol_coverage_incomplete"):
            validate_payload(self.payload, "2026-12-04", ["2330", "2317", "2303"])
        with self.assertRaisesRegex(ChipSyncError, "source_date_not_expected_trading_date"):
            validate_payload(self.payload, "2026-12-05", self.symbols)

    def test_missing_value_remains_null_and_zero_remains_zero(self):
        result = sync_latest(self.db, self.payload, "2026-12-04", self.symbols)
        self.assertEqual(result["unknown_cells"], 1)
        with sqlite3.connect(self.db) as conn:
            row = conn.execute(
                "SELECT concentration_1d, concentration_3d FROM chip_concentration_latest "
                "WHERE stock_id='2317'"
            ).fetchone()
        self.assertEqual(row, (None, 0.0))

    def test_table_has_only_required_columns_and_one_row_per_stock(self):
        sync_latest(self.db, self.payload, "2026-12-04", self.symbols)
        sync_latest(self.db, self.payload, "2026-12-04", self.symbols)
        with sqlite3.connect(self.db) as conn:
            columns = tuple(r[1] for r in conn.execute("PRAGMA table_info(chip_concentration_latest)"))
            count = conn.execute("SELECT COUNT(*) FROM chip_concentration_latest").fetchone()[0]
            self.assertEqual(columns, COLUMNS)
            self.assertEqual(count, 2)

    def test_older_payload_cannot_overwrite_newer_rows(self):
        sync_latest(self.db, self.payload, "2026-12-04", self.symbols)
        older = {**self.payload, "trade_date": "2026-12-03",
                 "rows": [{**r, "trade_date": "2026-12-03"} for r in self.payload["rows"]]}
        with self.assertRaisesRegex(ChipSyncError, "source_date_not_expected_trading_date"):
            sync_latest(self.db, older, "2026-12-04", self.symbols)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT MIN(trade_date) FROM chip_concentration_latest").fetchone()[0],
                             "2026-12-04")

    def test_newer_database_state_rejects_stale_batch(self):
        sync_latest(self.db, self.payload, "2026-12-04", self.symbols)
        newer = {**self.payload, "trade_date": "2026-12-05",
                 "rows": [{**r, "trade_date": "2026-12-05"} for r in self.payload["rows"]]}
        sync_latest(self.db, newer, "2026-12-05", self.symbols)
        with self.assertRaisesRegex(ChipSyncError, "refuse_stale_overwrite"):
            sync_latest(self.db, self.payload, "2026-12-04", self.symbols)

    def test_duplicate_stock_or_nonfinite_input_fails_before_write(self):
        duplicate = {**self.payload, "rows": self.payload["rows"] + [self.payload["rows"][0]]}
        with self.assertRaisesRegex(ChipSyncError, "empty_or_duplicate_stock_id"):
            sync_latest(self.db, duplicate, "2026-12-04", self.symbols)
        invalid = {**self.payload, "rows": [dict(r) for r in self.payload["rows"]]}
        invalid["rows"][0]["concentration_1d"] = float("nan")
        with self.assertRaisesRegex(ChipSyncError, "nonfinite_numeric_value"):
            sync_latest(self.db, invalid, "2026-12-04", self.symbols)
        with sqlite3.connect(self.db) as conn:
            self.assertIsNone(conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='chip_concentration_latest'"
            ).fetchone())

    def test_sqlite_error_rolls_back_every_row_and_schema_creation(self):
        old = {**self.payload, "trade_date": "2026-12-03",
               "rows": [{**r, "trade_date": "2026-12-03"} for r in self.payload["rows"]]}
        sync_latest(self.db, old, "2026-12-03", self.symbols)
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TRIGGER fail_chip_update BEFORE UPDATE ON chip_concentration_latest "
                         "WHEN NEW.stock_id='2317' BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaisesRegex(ChipSyncError, "sqlite_transaction_failed"):
            sync_latest(self.db, self.payload, "2026-12-04", self.symbols)
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute("SELECT stock_id,trade_date FROM chip_concentration_latest ORDER BY stock_id").fetchall()
        self.assertEqual(rows, [("2317", "2026-12-03"), ("2330", "2026-12-03")])

    def test_existing_database_is_required_and_not_created(self):
        with self.assertRaisesRegex(ChipSyncError, "target_database_missing"):
            sync_latest(Path(self.temp.name) / "missing.sqlite3", self.payload,
                        "2026-12-04", self.symbols)

    def test_three_matrices_project_only_requested_symbols_without_copying_history(self):
        matrices = {
            "concentration_1d": TinyMatrix(["2026-12-03", "2026-12-04"], ["2330", "2317", "3000"],
                                           [[1, 2, 99], [-7.74, None, 88]]),
            "concentration_3d": TinyMatrix(["2026-12-03", "2026-12-04"], ["2330", "2317", "3000"],
                                           [[1, 2, 99], [3.70, 0, 88]]),
            "concentration_5d": TinyMatrix(["2026-12-03", "2026-12-04"], ["2330", "2317", "3000"],
                                           [[1, 2, 99], [5.50, 1.25, 88]]),
        }
        payload, coverage = payload_from_matrices("2026-12-04", self.symbols, matrices)
        self.assertEqual([r["stock_id"] for r in payload["rows"]], self.symbols)
        self.assertEqual(coverage["concentration_1d"], {"symbols": 2, "valid": 1, "missing": 1})
        self.assertEqual(payload["rows"][0]["concentration_1d"], -7.74)


if __name__ == "__main__":
    unittest.main()

