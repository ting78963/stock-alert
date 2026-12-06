import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from urllib.error import HTTPError

from research.snowyowl_chip_artifact_transport_v1 import (
    ARTIFACT_MEMBER, ArtifactTransportError, ChipSyncError, create_empty_test_db,
    download_artifact_json, pull_and_sync, pull_latest_chip_artifact_and_sync, synthetic_payload,
)
from research.snowyowl_chip_history_v1 import persist_and_project


def archive_bytes(payload, member=ARTIFACT_MEMBER):
    raw = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, raw)
    return out.getvalue()


class Response:
    def __init__(self, body):
        self.body = body
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self, size=-1): return self.body[:size]


class FakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return Response(result)


class SnowyOwlArtifactTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "existing.sqlite3"
        create_empty_test_db(self.db)

    def rows(self, sql, params=()):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def tearDown(self):
        self.temp.cleanup()

    def metadata(self, artifact_id=42, expired=False, branch="research/snowyowl-chip-sync-v1",
                 name="synthetic-chip"):
        return json.dumps({"artifacts": [{"id": artifact_id,
            "name": name, "expired": expired,
            "size_in_bytes": 1000, "created_at": "2026-12-05T12:00:00Z",
            "workflow_run": {"head_branch": branch}}]}).encode()

    def test_1447_symbol_synthetic_artifact_download_and_atomic_sync(self):
        day = "2026-12-04"
        payload = synthetic_payload(day, 1447)
        archive = archive_bytes(payload)
        opener = FakeOpener([self.metadata(), archive])
        symbols = [f"S{i + 1:04d}" for i in range(1447)]
        result = pull_and_sync(self.db, "ting78963/stock-alert", "synthetic-chip",
            "dummy-test-token", day, symbols, branch="research/snowyowl-chip-sync-v1",
            required_data_class="SYNTHETIC_ONLY", opener=opener)
        self.assertEqual(result["rows_stored"], 1447)
        self.assertEqual(result["artifact_id"], 42)
        self.assertEqual(result["archive_bytes"], len(archive))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM chip_concentration_latest")[0][0], 1447)
        self.assertEqual(self.rows("SELECT trade_date FROM chip_concentration_latest LIMIT 1")[0][0], day)
        self.assertEqual(len(opener.requests), 2)
        for request, _ in opener.requests:
            self.assertEqual(request.get_header("Authorization"), "Bearer dummy-test-token")

    def test_repeated_same_day_sync_is_idempotent(self):
        day = "2026-12-04"
        payload = synthetic_payload(day, 2)
        archive = archive_bytes(payload)
        symbols = ["S0001", "S0002"]
        for _ in range(2):
            opener = FakeOpener([self.metadata(), archive])
            pull_and_sync(self.db, "ting78963/stock-alert", "synthetic-chip",
                "test-token", day, symbols, required_data_class="SYNTHETIC_ONLY", opener=opener)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM chip_concentration_latest")[0][0], 2)

    def test_expired_or_wrong_branch_artifact_is_rejected_before_download(self):
        for meta in (self.metadata(expired=True), self.metadata(branch="wrong")):
            opener = FakeOpener([meta])
            with self.assertRaisesRegex(ArtifactTransportError, "no_usable_artifact_found"):
                pull_and_sync(self.db, "ting78963/stock-alert", "synthetic-chip", "x",
                    "2026-12-04", ["S0001"], branch="research/snowyowl-chip-sync-v1", opener=opener)
            self.assertEqual(len(opener.requests), 1)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM sqlite_master WHERE name='chip_concentration_latest'")[0][0], 0)

    def test_download_http_error_is_sanitized_and_does_not_write(self):
        opener = FakeOpener([self.metadata(), HTTPError("https://secret.invalid", 403, "secret", {}, None)])
        with self.assertRaisesRegex(ArtifactTransportError, "github_artifact_http_403"):
            pull_and_sync(self.db, "ting78963/stock-alert", "synthetic-chip", "do-not-print",
                "2026-12-04", ["S0001"], opener=opener)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM sqlite_master WHERE name='chip_concentration_latest'")[0][0], 0)

    def test_stale_date_and_incomplete_universe_leave_database_unchanged(self):
        newer = synthetic_payload("2026-12-05", 2)
        from research.snowyowl_chip_sync_v1 import sync_latest
        sync_latest(self.db, newer, "2026-12-05", ["S0001", "S0002"])
        stale = synthetic_payload("2026-12-04", 2)
        opener = FakeOpener([self.metadata(), archive_bytes(stale)])
        with self.assertRaisesRegex(ChipSyncError, "refuse_stale_overwrite"):
            pull_and_sync(self.db, "ting78963/stock-alert", "synthetic-chip", "x",
                "2026-12-04", ["S0001", "S0002"], required_data_class="SYNTHETIC_ONLY", opener=opener)
        opener = FakeOpener([self.metadata(), archive_bytes(synthetic_payload("2026-12-04", 1))])
        with self.assertRaisesRegex(ChipSyncError, "symbol_coverage_incomplete"):
            pull_and_sync(self.db, "ting78963/stock-alert", "synthetic-chip", "x",
                "2026-12-04", ["S0001", "S0002"], opener=opener)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM chip_concentration_latest")[0][0], 2)
        self.assertEqual(self.rows("SELECT MIN(trade_date),MAX(trade_date) FROM chip_concentration_latest")[0],
                         ("2026-12-05", "2026-12-05"))

    def test_archive_requires_exact_safe_member(self):
        with self.assertRaisesRegex(ArtifactTransportError, "artifact_member_set_invalid"):
            download_artifact_json("ting78963/stock-alert", 1, "x", opener=FakeOpener([
                archive_bytes(synthetic_payload("2026-12-04", 1), "../evil.json")]))

    def test_render_downloads_actions_projected_f10_chip_package_without_projection(self):
        day = "2026-12-04"
        symbols = ["1101", "2330"]
        f10 = Path(self.temp.name) / "f10.sqlite3"
        with sqlite3.connect(f10) as conn:
            conn.execute("CREATE TABLE member(symbol TEXT PRIMARY KEY)")
            conn.executemany("INSERT INTO member VALUES(?)", [(sid,) for sid in symbols])
        provider = {"schema": "snowyowl_chip_snapshot_v1", "data_class": "PROVIDER_SNAPSHOT",
                    "trade_date": day, "source_symbol_count": 2,
                    "rows": [{"stock_id": sid, "trade_date": day,
                              "concentration_1d": 1.0, "concentration_3d": None,
                              "concentration_5d": -2.0} for sid in symbols]}
        package = persist_and_project(Path(self.temp.name) / "private-history.sqlite3",
                                      provider, day, symbols)["payload"]
        archive = archive_bytes(package)
        opener = FakeOpener([self.metadata(name="chip-latest"), archive])
        result = pull_latest_chip_artifact_and_sync(
            self.db, f10, "ting78963/snowyowl-chip-probe-test", "chip-latest",
            "dummy-test-token", day, branch="research/snowyowl-chip-sync-v1", opener=opener)
        self.assertEqual(result["rows_stored"], 2)
        self.assertEqual(result["json_bytes"], len(json.dumps(
            package, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM chip_concentration_latest")[0][0], 2)
        self.assertEqual(self.rows("SELECT concentration_3d FROM chip_concentration_latest "
                                   "WHERE stock_id='2330'")[0][0], None)

        corrupt = dict(package, rows_sha256="0" * 64)
        opener = FakeOpener([self.metadata(name="chip-latest"), archive_bytes(corrupt)])
        with self.assertRaisesRegex(ChipSyncError, "provider_rows_hash_mismatch"):
            pull_latest_chip_artifact_and_sync(
                self.db, f10, "ting78963/snowyowl-chip-probe-test", "chip-latest",
                "dummy-test-token", day, branch="research/snowyowl-chip-sync-v1", opener=opener)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM chip_concentration_latest")[0][0], 2)


if __name__ == "__main__":
    unittest.main()

