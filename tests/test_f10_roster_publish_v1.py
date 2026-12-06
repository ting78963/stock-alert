from __future__ import annotations

import base64
import hashlib
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from urllib.error import HTTPError

from research.f10_roster_publish_v1 import (
    ROSTER_PATH, build_roster_payload, load_roster_file, publish_once_after_f10,
    publish_roster, validate_roster_payload,
)
from research.month_revenue_actions_v1 import main as actions_main, make_synthetic_db
from research.month_revenue_artifact_v1 import _extract
from research.month_revenue_daily_v1 import _create_schema, create_snapshot_archive, merge_snapshot_db


def digest(symbols):
    return hashlib.sha256(("\n".join(symbols) + "\n").encode("ascii")).hexdigest()


class Response:
    def __init__(self, status, body):
        self.status = status
        self._body = json.dumps(body).encode("utf-8") if body is not None else b""

    def read(self, limit=-1):
        return self._body if limit < 0 else self._body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class F10RosterPublishTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "f10.sqlite3"
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE member(symbol TEXT PRIMARY KEY,added_at TEXT,source TEXT)")
            conn.executemany("INSERT INTO member VALUES(?,?,?)",
                             [("1101", "x", "test"), ("2330", "x", "test")])

    def tearDown(self):
        self.temp.cleanup()

    def test_reads_only_sorted_ids_and_emits_exact_minimal_fields(self):
        payload = build_roster_payload(self.db, "2026-12-06")
        self.assertEqual(set(payload), {"data_date", "symbols", "symbols_sha256"})
        self.assertEqual(payload["symbols"], ["1101", "2330"])
        self.assertEqual(payload["symbols_sha256"], digest(payload["symbols"]))
        self.assertEqual(load_roster_file(self._write(payload), "2026-12-06"), payload["symbols"])
        with self.assertRaisesRegex(ValueError, "roster_data_date_mismatch"):
            load_roster_file(self._write(payload), "2026-12-07")

    def _write(self, payload):
        path = self.root / "roster.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_hash_date_or_extra_fields_fail_closed(self):
        payload = build_roster_payload(self.db, "2026-12-06")
        wrong = {**payload, "symbols_sha256": "0" * 64}
        with self.assertRaisesRegex(ValueError, "roster_hash_mismatch"):
            validate_roster_payload(wrong)
        with self.assertRaisesRegex(ValueError, "roster_payload_fields_invalid"):
            validate_roster_payload({**payload, "names": ["must not be sent"]})

    def test_actions_synthetic_mode_rejects_bad_dynamic_roster_before_db_write(self):
        roster = self._write({"data_date": "2026-12-06", "symbols": ["1101"],
                              "symbols_sha256": "0" * 64})
        db = self.root / "must-not-create.sqlite3"
        artifact = self.root / "must-not-create.zip"
        output = StringIO()
        with redirect_stdout(output):
            result = actions_main(["--symbols-file", str(roster), "--db", str(db),
                                   "--artifact-output", str(artifact),
                                   "--as-of-date", "2026-12-06", "--target-period", "2026-11",
                                   "--mode", "synthetic"])
        self.assertEqual(result, 2)
        self.assertFalse(db.exists())
        self.assertFalse(artifact.exists())
        self.assertIn('"status": "STOPPED"', output.getvalue())

    def test_create_and_update_private_contents_file_with_no_database_payload(self):
        payload = build_roster_payload(self.db, "2026-12-06")
        calls = []

        def opener(req, timeout):
            calls.append((req.method, req.full_url, timeout, req.data))
            if req.method == "GET":
                raise HTTPError(req.full_url, 404, "missing", {}, None)
            body = json.loads(req.data)
            decoded = json.loads(base64.b64decode(body["content"]))
            self.assertEqual(set(decoded), {"data_date", "symbols", "symbols_sha256"})
            self.assertEqual(decoded, payload)
            self.assertNotIn("member", str(decoded))
            return Response(201, {"content": {"sha": "new-file-sha"}})

        result = publish_roster(payload, "test-token-not-real", opener=opener)
        self.assertEqual(result["status"], "PUBLISHED")
        self.assertEqual([x[0] for x in calls], ["GET", "PUT"])
        self.assertTrue(all(x[2] == 5 for x in calls))
        self.assertTrue(all("Authorization" not in str(x[3]) for x in calls))
        self.assertEqual(ROSTER_PATH, "data/f10_roster.json")

    def test_same_payload_is_idempotent_and_does_not_create_commit(self):
        payload = build_roster_payload(self.db, "2026-12-06")
        packed = base64.b64encode(json.dumps(payload).encode()).decode()
        methods = []

        def opener(req, timeout):
            methods.append(req.method)
            return Response(200, {"sha": "existing", "content": packed})

        result = publish_roster(payload, "test-token-not-real", opener=opener)
        self.assertEqual(result["status"], "UNCHANGED")
        self.assertEqual(methods, ["GET"])

    def test_changed_f10_membership_updates_only_roster_file_using_current_blob_sha(self):
        existing = {"data_date": "2026-12-05", "symbols": ["1101"],
                    "symbols_sha256": digest(["1101"])}
        latest = {"data_date": "2026-12-06", "symbols": ["1101", "2330"],
                  "symbols_sha256": digest(["1101", "2330"])}
        packed = base64.b64encode(json.dumps(existing).encode()).decode()
        calls = []

        def opener(req, timeout):
            calls.append(req)
            if req.method == "GET":
                return Response(200, {"sha": "blob-current", "content": packed})
            body = json.loads(req.data)
            self.assertEqual(body["sha"], "blob-current")
            self.assertEqual(json.loads(base64.b64decode(body["content"])), latest)
            self.assertEqual(set(json.loads(base64.b64decode(body["content"]))),
                             {"data_date", "symbols", "symbols_sha256"})
            return Response(200, {"content": {"sha": "blob-next"}})

        result = publish_roster(latest, "test-token-not-real", opener=opener)
        self.assertEqual(result["status"], "PUBLISHED")
        self.assertEqual([req.method for req in calls], ["GET", "PUT"])

    def test_older_roster_cannot_overwrite_newer_private_file(self):
        payload = build_roster_payload(self.db, "2026-12-05")
        newer = build_roster_payload(self.db, "2026-12-06")
        packed = base64.b64encode(json.dumps(newer).encode()).decode()
        methods = []

        def opener(req, timeout):
            methods.append(req.method)
            return Response(200, {"sha": "existing", "content": packed})

        with self.assertRaisesRegex(ValueError, "older_roster_would_overwrite_newer"):
            publish_roster(payload, "test-token-not-real", opener=opener)
        self.assertEqual(methods, ["GET"])

    def test_publish_failure_is_bounded_sanitized_and_not_repeated_same_day(self):
        marker = self.root / "daily_maintenance_state" / "roster.json"
        result = publish_once_after_f10(self.db, "2026-12-06", marker, "", opener=None)
        self.assertEqual(result, {"status": "FAILED", "reason": "RosterPublishError"})
        self.assertNotIn("token", marker.read_text(encoding="utf-8").lower())
        second = publish_once_after_f10(self.db, "2026-12-06", marker, "test-token-not-real")
        self.assertEqual(second, {"status": "ALREADY_ATTEMPTED"})

    def test_worker_hook_is_default_off_and_after_existing_restart_gate(self):
        worker = (Path(__file__).resolve().parents[1] /
                  "production_worker_v2_shared_ws.py").read_text(encoding="utf-8")
        self.assertIn('os.environ.get("F10_ROSTER_PUBLISH_ENABLED", "0").strip() != "1"', worker)
        restart = worker.index("maybe_restart_after_maintenance(day,stage_done,notified_at)")
        publish = worker.index("_optional_f10_roster_publish(day)", restart)
        self.assertGreater(publish, restart)
        self.assertIn('if rc==0 and mode=="update":', worker)
        self.assertIn('if "F10" in stage_done:', worker)

    def test_workflow_templates_consume_verified_roster_and_remain_unscheduled(self):
        root = Path(__file__).resolve().parents[1] / "research" / "workflows"
        provider = (root / "month-revenue-provider-private-workflow-v1.yml.template").read_text()
        synthetic = (root / "month-revenue-private-artifact-test-v1.yml.template").read_text()
        self.assertIn("--symbols-file data/f10_roster.json", provider)
        self.assertIn("workflow_dispatch:", provider)
        self.assertNotIn("schedule:", provider)
        self.assertIn("workflow_dispatch:", synthetic)
        self.assertNotIn("schedule:", synthetic)
        self.assertIn("symbols_sha256", synthetic)
        self.assertNotIn("range(1447)", synthetic)

    def test_dynamic_f10_roster_drives_synthetic_actions_artifact_and_sqlite_merge(self):
        payload = build_roster_payload(self.db, "2026-12-06")
        roster_file = self._write(payload)
        symbols = load_roster_file(roster_file, "2026-12-06")
        staging = self.root / "actions.sqlite3"
        target = self.root / "render-temp.sqlite3"
        archive = self.root / "artifact.zip"
        extract_dir = self.root / "extract"
        extract_dir.mkdir()
        make_synthetic_db(staging, symbols, "2026-11")
        manifest = create_snapshot_archive(
            staging, archive, symbols, target_period="2026-11", as_of_date="2026-12-06",
            data_class="SYNTHETIC_ONLY")
        snapshot_db, extracted_manifest = _extract(archive.read_bytes(), extract_dir)
        self.assertEqual(extracted_manifest["f10_symbols_sha256"], payload["symbols_sha256"])
        with sqlite3.connect(target) as conn:
            _create_schema(conn)
            conn.commit()
        result = merge_snapshot_db(target, snapshot_db, manifest, symbols, "2026-12-06")
        self.assertEqual(result["status"], "PASS")
        with sqlite3.connect(target) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(DISTINCT stock_id) FROM "
                                           "stock_month_revenue").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
