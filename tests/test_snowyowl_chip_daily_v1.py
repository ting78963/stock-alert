import json
import ast
import io
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from research.snowyowl_chip_daily_producer_v1 import (
    NoCurrentTradeDate, ProducerError, build_latest_payload, produce,
)
from research.snowyowl_chip_daily_v1 import (
    ChipMaintenanceError, build_flex, daily_tick, enabled_worker_tick,
)
from research.snowyowl_chip_artifact_transport_v1 import (
    ARTIFACT_MEMBER, pull_provider_artifact_and_sync,
)
from research.snowyowl_chip_sync_v1 import (
    ChipSyncError, load_f10_symbols, project_provider_payload, read_latest_for_day,
)

TPE = ZoneInfo("Asia/Taipei")
DAY = "2026-12-04"


class ILoc:
    def __init__(self, rows):
        self.rows = rows

    def __getitem__(self, index):
        r, c = index
        return self.rows[r][c]


class Matrix:
    def __init__(self, index, columns, rows):
        self.index, self.columns, self.rows = index, columns, rows
        self.shape = (len(index), len(columns))
        self.iloc = ILoc(rows)


class Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.body[:size]


class Opener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def open(self, request, timeout=None):
        self.calls.append((request, timeout))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return Response(response)


class MSMP:
    def __init__(self, matrices):
        self.matrices = matrices
        self.calls = []

    def get(self, table, field):
        self.calls.append((table, field))
        key = {"籌碼集中度_1日": "concentration_1d",
               "籌碼集中度_3日": "concentration_3d",
               "籌碼集中度_5日": "concentration_5d"}[field]
        return self.matrices[key]


class SnowyOwlChipDailyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.f10 = self.root / "f10.sqlite3"
        self.db = self.root / "history.sqlite3"
        self.state = self.root / "state" / "chip.json"
        with sqlite3.connect(self.f10) as conn:
            conn.execute("CREATE TABLE member(symbol TEXT PRIMARY KEY, added_at TEXT, source TEXT)")
            conn.executemany("INSERT INTO member VALUES(?,?,?)", [
                ("2330", "x", "fixture"), ("2317", "x", "fixture"), ("0050", "x", "fixture")
            ])
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE existing(value TEXT)")

    def tearDown(self):
        self.tmp.cleanup()

    def provider_payload(self):
        return {"schema": "snowyowl_chip_snapshot_v1", "data_class": "PROVIDER_SNAPSHOT",
                "trade_date": DAY, "source_symbol_count": 4, "rows": [
                    {"stock_id": "2330", "trade_date": DAY, "concentration_1d": -7.74,
                     "concentration_3d": 3.70, "concentration_5d": 5.50},
                    {"stock_id": "2317", "trade_date": DAY, "concentration_1d": None,
                     "concentration_3d": 0, "concentration_5d": -1.0},
                    {"stock_id": "0050", "trade_date": DAY, "concentration_1d": 1,
                     "concentration_3d": 2, "concentration_5d": None},
                    {"stock_id": "9999", "trade_date": DAY, "concentration_1d": 8,
                     "concentration_3d": 9, "concentration_5d": 10},
                ]}

    def test_producer_reads_matrices_sequentially_and_preserves_null_zero_negative(self):
        matrices = {
            "concentration_1d": Matrix(["2026-12-03", DAY], ["2330", "2317"], [[1, 2], [-7.74, None]]),
            "concentration_3d": Matrix(["2026-12-03", DAY], ["2330", "2317"], [[1, 2], [0, -3.5]]),
            "concentration_5d": Matrix(["2026-12-03", DAY], ["2330", "2317"], [[1, 2], [5.5, None]]),
        }
        api = type("API", (), {"MSMP": MSMP(matrices)})()
        payload = build_latest_payload(api, DAY)
        self.assertEqual(payload["source_symbol_count"], 2)
        by_symbol = {row["stock_id"]: row for row in payload["rows"]}
        self.assertEqual(by_symbol["2330"]["concentration_1d"], -7.74)
        self.assertEqual(by_symbol["2317"]["concentration_1d"], None)
        self.assertEqual(by_symbol["2317"]["concentration_3d"], -3.5)
        self.assertEqual(len(api.MSMP.calls), 3)
        self.assertTrue(all(call[0] == "其他_籌碼集中" for call in api.MSMP.calls))

    def test_producer_refuses_matrix_without_current_day_and_mixed_universe(self):
        old = Matrix(["2026-12-03"], ["2330"], [[1]])
        matrices = {key: old for key in ("concentration_1d", "concentration_3d", "concentration_5d")}
        api = type("API", (), {"MSMP": MSMP(matrices)})()
        with self.assertRaises(NoCurrentTradeDate):
            build_latest_payload(api, DAY)
        matrices = {
            "concentration_1d": Matrix([DAY], ["2330"], [[1]]),
            "concentration_3d": Matrix([DAY], ["2317"], [[1]]),
            "concentration_5d": Matrix([DAY], ["2330"], [[1]]),
        }
        api = type("API", (), {"MSMP": MSMP(matrices)})()
        with self.assertRaisesRegex(ProducerError, "MATRIX_SYMBOLS"):
            build_latest_payload(api, DAY)

    def test_producer_no_current_data_is_bounded_and_writes_no_file(self):
        out = self.root / "out.json"
        out.write_text("stale-artifact", encoding="utf-8")
        now = datetime(2026, 12, 4, 21, 0, tzinfo=TPE)
        waits = []
        rc = produce(out, attempts=3, retry_seconds=300, now=now,
                     login=lambda: (_ for _ in ()).throw(NoCurrentTradeDate("date", "missing")),
                     sleep=waits.append)
        self.assertEqual(rc, 0)
        self.assertEqual(waits, [300, 300])
        self.assertFalse(out.exists())

    def test_live_f10_roster_is_read_only_and_provider_projection_uses_null(self):
        symbols = load_f10_symbols(self.f10)
        before = self.f10.stat().st_mtime_ns
        projected, coverage = project_provider_payload(self.provider_payload(), DAY, symbols)
        self.assertEqual(len(projected["rows"]), 3)
        self.assertEqual(coverage["symbols"], 3)
        self.assertEqual(coverage["valid"], {"concentration_1d": 2, "concentration_3d": 3,
                                               "concentration_5d": 2})
        by_symbol = {row["stock_id"]: row for row in projected["rows"]}
        self.assertEqual(by_symbol["2317"]["concentration_3d"], 0)
        self.assertEqual(by_symbol["2317"]["concentration_1d"], None)
        self.assertEqual(self.f10.stat().st_mtime_ns, before)

    def test_private_artifact_project_and_atomic_f10_sync_integration(self):
        payload = self.provider_payload()
        raw = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
        archive_buffer = io.BytesIO()
        with zipfile.ZipFile(archive_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(ARTIFACT_MEMBER, raw)
        metadata = json.dumps({"artifacts": [{"id": 52, "name": "chip-daily",
            "expired": False, "size_in_bytes": len(archive_buffer.getvalue()),
            "created_at": "2026-12-04T13:00:00Z",
            "workflow_run": {"head_branch": "main"}}]}).encode()
        opener = Opener([metadata, archive_buffer.getvalue()])
        result = pull_provider_artifact_and_sync(
            self.db, self.f10, "ting78963/snowyowl-chip-probe-test", "chip-daily",
            "fixture-token-never-logged", DAY, branch="main", opener=opener,
        )
        self.assertEqual(result["rows_stored"], 3)
        self.assertEqual(result["artifact_id"], 52)
        self.assertEqual(len(opener.calls), 2)
        with sqlite3.connect(self.db) as conn:
            stored = conn.execute("SELECT COUNT(*),MIN(trade_date),MAX(trade_date) "
                                  "FROM chip_concentration_latest").fetchone()
        self.assertEqual(stored, (3, DAY, DAY))

    def test_f10_missing_db_fails_without_creating_it(self):
        missing = self.root / "absent.sqlite3"
        with self.assertRaisesRegex(ChipSyncError, "f10_database_missing"):
            load_f10_symbols(missing)
        self.assertFalse(missing.exists())

    def test_missing_provider_symbol_is_null_not_zero(self):
        payload = self.provider_payload()
        payload["rows"] = [row for row in payload["rows"] if row["stock_id"] != "0050"]
        payload["source_symbol_count"] = len(payload["rows"])
        projected, coverage = project_provider_payload(payload, DAY, ["0050"])
        self.assertEqual(projected["rows"][0]["concentration_1d"], None)
        self.assertEqual(coverage["missing"]["concentration_1d"], 1)

    def test_provider_payload_truncation_and_stale_day_are_rejected(self):
        bad = self.provider_payload()
        bad["source_symbol_count"] = 3
        with self.assertRaisesRegex(ChipSyncError, "provider_source_count_mismatch"):
            project_provider_payload(bad, DAY, ["2330"])
        with self.assertRaisesRegex(ChipSyncError, "source_date_not_expected_trading_date"):
            project_provider_payload(self.provider_payload(), "2026-12-05", ["2330"])

    def test_same_day_read_returns_fresh_rows_only(self):
        from research.snowyowl_chip_sync_v1 import sync_latest
        symbols = load_f10_symbols(self.f10)
        projected, _ = project_provider_payload(self.provider_payload(), DAY, symbols)
        sync_latest(self.db, projected, DAY, symbols)
        self.assertEqual(read_latest_for_day(self.db, "2330", DAY)["concentration_1d"], -7.74)
        self.assertIsNone(read_latest_for_day(self.db, "2330", "2026-12-05"))
        self.assertIsNone(read_latest_for_day(self.root / "missing.sqlite3", "2330", DAY))

    def test_removed_f10_member_is_removed_atomically_from_latest_table(self):
        from research.snowyowl_chip_sync_v1 import sync_latest
        symbols = load_f10_symbols(self.f10)
        projected, _ = project_provider_payload(self.provider_payload(), DAY, symbols)
        sync_latest(self.db, projected, DAY, symbols)
        next_day = "2026-12-07"
        current = ["2330", "2317"]
        payload = {"schema": "snowyowl_chip_snapshot_v1", "trade_date": next_day,
                   "rows": [{"stock_id": sid, "trade_date": next_day,
                             "concentration_1d": 1, "concentration_3d": 2,
                             "concentration_5d": 3} for sid in current]}
        sync_latest(self.db, payload, next_day, current)
        with sqlite3.connect(self.db) as conn:
            stored = conn.execute("SELECT stock_id FROM chip_concentration_latest ORDER BY stock_id").fetchall()
        self.assertEqual(stored, [("2317",), ("2330",)])

    def test_sqlite_failure_rolls_back_member_removal_and_all_updates(self):
        from research.snowyowl_chip_sync_v1 import sync_latest
        old_day = "2026-12-03"
        old_symbols = ["2317", "2330", "9999"]
        old_payload = {"schema": "snowyowl_chip_snapshot_v1", "trade_date": old_day,
            "rows": [{"stock_id": sid, "trade_date": old_day, "concentration_1d": 1,
                      "concentration_3d": 2, "concentration_5d": 3} for sid in old_symbols]}
        sync_latest(self.db, old_payload, old_day, old_symbols)
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TRIGGER reject_chip BEFORE UPDATE ON chip_concentration_latest "
                         "WHEN NEW.stock_id='2317' BEGIN SELECT RAISE(ABORT,'injected'); END")
        new_symbols = ["2317", "2330"]
        new_day = "2026-12-04"
        new_payload = {"schema": "snowyowl_chip_snapshot_v1", "trade_date": new_day,
            "rows": [{"stock_id": sid, "trade_date": new_day, "concentration_1d": 4,
                      "concentration_3d": 5, "concentration_5d": 6} for sid in new_symbols]}
        with self.assertRaisesRegex(ChipSyncError, "sqlite_transaction_failed"):
            sync_latest(self.db, new_payload, new_day, new_symbols)
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute("SELECT stock_id,trade_date FROM chip_concentration_latest ORDER BY stock_id").fetchall()
        self.assertEqual(rows, [(sid, old_day) for sid in old_symbols])

    def test_not_due_and_holiday_do_not_download_or_send(self):
        calls = []
        before = datetime(2026, 12, 4, 20, 59, tzinfo=TPE)
        self.assertEqual(daily_tick(before, state_path=self.state,
            is_trading_day=lambda day: calls.append("calendar") or True,
            puller=lambda *args, **kwargs: calls.append("pull"), sender=lambda card: calls.append("send")), "not_due")
        self.assertEqual(calls, [])
        due = datetime(2026, 12, 5, 21, 0, tzinfo=TPE)
        self.assertEqual(daily_tick(due, state_path=self.state,
            is_trading_day=lambda day: False,
            puller=lambda *args, **kwargs: self.fail("holiday must not pull"),
            sender=lambda card: self.fail("holiday must not send")), "closed")

    def test_success_updates_once_then_sends_independent_flex_once_across_restart(self):
        now = datetime(2026, 12, 4, 21, 1, tzinfo=TPE)
        env = {"SNOWYOWL_GITHUB_TOKEN": "fixture-only"}
        calls = {"pull": 0, "send": 0}
        result = {"trade_date": DAY, "rows_stored": 3, "f10_coverage": {
            "symbols": 3, "valid": {"concentration_1d": 2, "concentration_3d": 2,
                                      "concentration_5d": 1}}}

        def pull(*args, **kwargs):
            calls["pull"] += 1
            return result

        def send(card):
            calls["send"] += 1
            self.assertEqual(card["type"], "flex")
            self.assertIn("1 日資料", json.dumps(card, ensure_ascii=False))
            self.assertNotIn("-7.74", json.dumps(card, ensure_ascii=False))

        self.assertEqual(daily_tick(now, state_path=self.state, environ=env,
            is_trading_day=lambda day: True, puller=pull, sender=send, clock=lambda: 1000),
            "updated_and_reported")
        self.assertEqual(daily_tick(now, state_path=self.state, environ=env,
            is_trading_day=lambda day: self.fail("must restore terminal state"),
            puller=pull, sender=send, clock=lambda: 1001), "already_done")
        self.assertEqual(calls, {"pull": 1, "send": 1})

    def test_bounded_update_failures_report_once_and_never_escape(self):
        now = datetime(2026, 12, 4, 21, 0, tzinfo=TPE)
        env = {"SNOWYOWL_GITHUB_TOKEN": "fixture-only"}
        calls = {"pull": 0, "send": 0}

        def failed_pull(*args, **kwargs):
            calls["pull"] += 1
            raise OSError("must not leak")

        def send(card):
            calls["send"] += 1
            self.assertIn("資料未取得", json.dumps(card, ensure_ascii=False))

        clock = [1000]
        for _ in range(3):
            status = daily_tick(now, state_path=self.state, environ=env,
                is_trading_day=lambda day: True, puller=failed_pull, sender=send,
                clock=lambda: clock[0])
            if status == "update_retry":
                clock[0] += 301
        self.assertEqual(status, "failed_and_reported")
        self.assertEqual(calls, {"pull": 3, "send": 1})
        state = json.loads(self.state.read_text())
        self.assertEqual(state["attempts"], 3)
        self.assertEqual(state["report_status"], "sent")

    def test_line_failure_is_at_most_once_and_core_hook_contains_errors(self):
        now = datetime(2026, 12, 4, 21, 0, tzinfo=TPE)
        calls = {"pull": 0, "send": 0}
        env = {"SNOWYOWL_GITHUB_TOKEN": "fixture-only"}

        def pull(*args, **kwargs):
            calls["pull"] += 1
            return {"trade_date": DAY, "f10_coverage": {"symbols": 1, "valid": {}}}

        def broken_send(card):
            calls["send"] += 1
            raise TimeoutError("uncertain remote result")

        self.assertEqual(daily_tick(now, state_path=self.state, environ=env,
            is_trading_day=lambda day: True, puller=pull, sender=broken_send, clock=lambda: 10), "report_failed")
        self.assertEqual(daily_tick(now, state_path=self.state, environ=env,
            is_trading_day=lambda day: True, puller=pull, sender=broken_send, clock=lambda: 10), "already_done")
        self.assertEqual(calls, {"pull": 1, "send": 1})
        with patch.dict("os.environ", {"SNOWYOWL_CHIP_SYNC_ENABLED": "1"}), \
                patch("research.snowyowl_chip_daily_v1.daily_tick", side_effect=OSError("hidden")):
            self.assertEqual(enabled_worker_tick(now, worker_globals={"STATE_ROOT": self.root,
                "is_scheduled_open": lambda day: True}), "isolated_failure")

    def test_line_sender_false_is_not_recorded_as_sent(self):
        now = datetime(2026, 12, 4, 21, 0, tzinfo=TPE)
        env = {"SNOWYOWL_GITHUB_TOKEN": "fixture-only"}
        result = {"trade_date": DAY, "rows_stored": 1,
                  "f10_coverage": {"symbols": 1, "valid": {}}}
        status = daily_tick(now, state_path=self.state, environ=env,
            is_trading_day=lambda day: True, puller=lambda *a, **k: result,
            sender=lambda card: False, clock=lambda: 10)
        self.assertEqual(status, "report_failed")
        self.assertEqual(json.loads(self.state.read_text())["report_status"], "failed")

    def test_flex_has_counts_only_and_no_raw_values(self):
        payload = build_flex(DAY, "已更新", {"f10_coverage": {
            "symbols": 1447, "valid": {"concentration_1d": 1435,
                "concentration_3d": 1435, "concentration_5d": 1435}}})
        text = json.dumps(payload, ensure_ascii=False)
        self.assertIn("1,435 / 1,447", text)
        self.assertNotIn("-7.74", text)

    def test_state_write_failure_is_contained_by_worker_hook(self):
        now = datetime(2026, 12, 4, 21, 0, tzinfo=TPE)
        with patch.dict("os.environ", {"SNOWYOWL_CHIP_SYNC_ENABLED": "1"}), \
                patch("research.snowyowl_chip_daily_v1._atomic_json", side_effect=PermissionError):
            self.assertEqual(enabled_worker_tick(now, worker_globals={"STATE_ROOT": self.root,
                "is_scheduled_open": lambda day: True}), "isolated_failure")

    def test_worker_core_paths_do_not_depend_on_chip_module(self):
        source = Path(__file__).resolve().parents[1] / "production_worker_v2_shared_ws.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        self.assertIn("f10_maintenance_loop", functions)
        self.assertIn("daily_history_maintenance_loop", functions)
        self.assertIn("_optional_chip_maintenance_tick", functions)
        for name in ("preflight", "launch_b", "route_message", "main", "wait_session"):
            if name in functions:
                refs = {node.id for node in ast.walk(functions[name]) if isinstance(node, ast.Name)}
                self.assertNotIn("enabled_worker_tick", refs)
        for name in ("f10_maintenance_loop", "daily_history_maintenance_loop"):
            refs = {node.id for node in ast.walk(functions[name]) if isinstance(node, ast.Name)}
            self.assertIn("_optional_chip_maintenance_tick", refs)
        refs = {node.id for node in ast.walk(functions["_optional_chip_maintenance_tick"]) if isinstance(node, ast.Name)}
        self.assertIn("enabled_worker_tick", refs)
        preflight_refs = {node.id for node in ast.walk(functions["preflight"]) if isinstance(node, ast.Name)}
        self.assertNotIn("SNOWYOWL_CHIP_SYNC_ENABLED", preflight_refs)


if __name__ == "__main__":
    unittest.main()
