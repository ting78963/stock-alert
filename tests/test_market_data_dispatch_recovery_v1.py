from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from research import monthly_maintenance_report_v1 as maintenance


TPE = ZoneInfo("Asia/Taipei")
DAY = "2026-12-09"
NOW = datetime(2026, 12, 9, 21, 10, tzinfo=TPE)


def _run(status="queued", conclusion=None):
    return {"id": 31, "created_at": "2026-12-09T13:05:00Z",
            "head_branch": "main", "event": "workflow_dispatch",
            "status": status, "conclusion": conclusion}


class MarketDataDispatchRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.state = maintenance._initial(DAY)
        self.calls = []

    def request(self, runs=None, jobs=None):
        def call(method, url, body=None):
            self.calls.append((method, url, body))
            if method == "POST":
                return {}
            if "/jobs?" in url:
                return {"jobs": jobs or []}
            return {"workflow_runs": runs or []}
        return call

    def test_no_run_dispatches_once_and_persists_before_side_effect(self):
        snapshots = []
        def persist(state):
            snapshots.append((state["upstream_dispatches"], state["upstream_last_action"]))
        result = maintenance.coordinate_upstream(
            self.state, DAY, "not-a-real-token", "owner/private",
            now=NOW, request_json=self.request(), persist=persist)
        self.assertEqual(result["reason"], "workflow_dispatched")
        self.assertEqual(snapshots, [(1, "dispatch")])
        post = [c for c in self.calls if c[0] == "POST"]
        self.assertEqual(len(post), 1)
        self.assertEqual(post[0][2]["inputs"], {"run_chip": "true", "run_revenue": "true"})
        # Restart from the persisted dict; a missing run is not blindly re-dispatched
        # during the cooldown window.
        again = maintenance.coordinate_upstream(
            self.state, DAY, "not-a-real-token", "owner/private",
            now=NOW, request_json=self.request())
        self.assertEqual(again["reason"], "dispatch_cooldown")
        self.assertEqual(len([c for c in self.calls if c[0] == "POST"]), 1)

    def test_running_workflow_is_never_duplicated(self):
        result = maintenance.coordinate_upstream(
            self.state, DAY, "not-a-real-token", "owner/private",
            now=NOW, request_json=self.request(runs=[_run()]))
        self.assertEqual(result["reason"], "workflow_running")
        self.assertEqual([c for c in self.calls if c[0] == "POST"], [])

    def test_dispatch_can_select_revenue_only_on_chip_holiday(self):
        self.state["modules"]["chip"].update(status="closed", summary=None)
        self.state["modules"]["revenue"].update(status="pending")
        result = maintenance.coordinate_upstream(
            self.state, DAY, "not-a-real-token", "owner/private",
            now=NOW, request_json=self.request())
        post = [c for c in self.calls if c[0] == "POST"][0]
        self.assertEqual(result["reason"], "workflow_dispatched")
        self.assertEqual(post[2]["inputs"], {"run_chip": "false", "run_revenue": "true"})

    def test_calendar_unknown_never_dispatches_chip_job(self):
        result = maintenance.coordinate_upstream(
            self.state, DAY, "not-a-real-token", "owner/private",
            now=NOW, request_json=self.request(), eligible_modules={"revenue"})
        post = [c for c in self.calls if c[0] == "POST"][0]
        self.assertEqual(result["reason"], "workflow_dispatched")
        self.assertEqual(post[2]["inputs"], {"run_chip": "false", "run_revenue": "true"})

    def test_only_failed_module_job_is_rerun(self):
        self.state["modules"]["chip"].update(status="done", summary={"ok": True})
        self.state["modules"]["revenue"].update(status="pending")
        jobs = [
            {"id": 41, "name": "chip", "conclusion": "success"},
            {"id": 42, "name": "revenue", "conclusion": "failure"},
        ]
        result = maintenance.coordinate_upstream(
            self.state, DAY, "not-a-real-token", "owner/private",
            now=NOW, request_json=self.request(runs=[_run("completed", "failure")], jobs=jobs))
        posts = [c for c in self.calls if c[0] == "POST"]
        self.assertEqual(result["reason"], "failed_job_rerun")
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0][1].endswith("/actions/jobs/42/rerun"))
        self.assertEqual(self.state["upstream_reruns"]["revenue"], 1)

    def test_completed_workflow_returns_only_successful_module(self):
        self.state["modules"]["chip"].update(status="done")
        jobs = [
            {"id": 41, "name": "chip", "conclusion": "success"},
            {"id": 42, "name": "revenue", "conclusion": "success"},
        ]
        result = maintenance.coordinate_upstream(
            self.state, DAY, "not-a-real-token", "owner/private",
            now=NOW, request_json=self.request(runs=[_run("completed", "success")], jobs=jobs))
        self.assertEqual(result["ready"], {"revenue"})
        self.assertFalse(result["waiting"])
        self.assertEqual([c for c in self.calls if c[0] == "POST"], [])

    def test_other_branch_and_previous_taipei_day_runs_are_ignored(self):
        other_branch = dict(_run(), id=22, head_branch="codex/test")
        previous_local_day = dict(_run(), id=23, created_at="2026-12-08T15:59:00Z")
        result = maintenance.coordinate_upstream(
            self.state, DAY, "not-a-real-token", "owner/private",
            now=NOW, request_json=self.request(runs=[other_branch, previous_local_day]))
        self.assertEqual(result["reason"], "workflow_dispatched")
        posts = [c for c in self.calls if c[0] == "POST"]
        self.assertEqual(len(posts), 1)

    def test_successful_producer_but_failed_sync_retries_sync_only(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "state.json"
            clock = [1000]
            counts = {"chip": 0, "revenue": 0}
            send_count = []
            def gate(_state, _local, _persist, _eligible):
                return {"ready": {"chip", "revenue"}, "waiting": False,
                        "reason": "workflow_success"}
            def chip():
                counts["chip"] += 1
                return {"trade_date": DAY}
            def revenue_fail_once():
                counts["revenue"] += 1
                if counts["revenue"] == 1:
                    raise RuntimeError("isolated sync failure")
                return {"data_updated_date": DAY}
            first = maintenance.daily_tick(
                NOW, state_path=state_path, is_trading_day=lambda _d: True,
                chip_update=chip, revenue_update=revenue_fail_once,
                sender=lambda card: send_count.append(card) or True,
                clock=lambda: clock[0], upstream_gate=gate)
            self.assertEqual(first, "module_retry")
            clock[0] += maintenance.RETRY_SECONDS
            second = maintenance.daily_tick(
                NOW, state_path=state_path, is_trading_day=lambda _d: True,
                chip_update=chip, revenue_update=revenue_fail_once,
                sender=lambda card: send_count.append(card) or True,
                clock=lambda: clock[0], upstream_gate=gate)
            self.assertEqual(second, "reported")
            self.assertEqual(counts, {"chip": 1, "revenue": 2})
            self.assertEqual(len(send_count), 1)

    def test_daily_tick_waits_for_producer_then_syncs_and_recovers_completion(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "state.json"
            now_epoch = [1000]
            sender_calls = []
            gate_states = iter([
                {"ready": set(), "waiting": True, "reason": "workflow_dispatched"},
                {"ready": {"chip", "revenue"}, "waiting": False, "reason": "workflow_success"},
            ])
            def gate(_state, _local, _persist, _eligible):
                return next(gate_states)
            def revenue_fail():
                raise RuntimeError("synthetic")
            first = maintenance.daily_tick(
                NOW, state_path=state_path, is_trading_day=lambda _d: True,
                chip_update=lambda: {"trade_date": DAY},
                revenue_update=revenue_fail,
                sender=lambda card: sender_calls.append(card) or True,
                clock=lambda: now_epoch[0], upstream_gate=gate)
            self.assertEqual(first, "upstream_wait")
            self.assertEqual(sender_calls, [])
            now_epoch[0] += maintenance.UPSTREAM_COOLDOWN_SECONDS
            second = maintenance.daily_tick(
                NOW, state_path=state_path, is_trading_day=lambda _d: True,
                chip_update=lambda: {"trade_date": DAY},
                revenue_update=lambda: {"data_updated_date": DAY},
                sender=lambda card: sender_calls.append(card) or True,
                clock=lambda: now_epoch[0], upstream_gate=gate)
            self.assertEqual(second, "reported")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["modules"]["chip"]["status"], "done")
            self.assertEqual(state["modules"]["revenue"]["status"], "done")
            self.assertEqual(len(sender_calls), 1)

    def test_holiday_skips_chip_and_still_runs_revenue(self):
        with tempfile.TemporaryDirectory() as temp:
            calls = {"chip": 0, "revenue": 0}
            now_epoch = [1000]
            result = maintenance.daily_tick(
                NOW, state_path=Path(temp) / "state.json",
                is_trading_day=lambda _d: False,
                chip_update=lambda: calls.__setitem__("chip", calls["chip"] + 1),
                revenue_update=lambda: calls.__setitem__("revenue", calls["revenue"] + 1)
                                  or {"data_updated_date": DAY},
                sender=lambda _card: True, clock=lambda: now_epoch[0])
            self.assertEqual(result, "reported")
            self.assertEqual(calls, {"chip": 0, "revenue": 1})

    def test_render_restart_preserves_dispatch_cooldown(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "state.json"
            def gate(state, local, persist, eligible):
                return maintenance.coordinate_upstream(
                    state, DAY, "not-a-real-token", "owner/private",
                    now=local, request_json=self.request(), persist=persist,
                    eligible_modules=eligible)
            clock = [int(NOW.timestamp())]
            first = maintenance.daily_tick(
                NOW, state_path=state_path, is_trading_day=lambda _d: True,
                chip_update=lambda: self.fail("must wait for Actions"),
                revenue_update=lambda: self.fail("must wait for Actions"),
                sender=lambda _card: True, clock=lambda: clock[0], upstream_gate=gate)
            self.assertEqual(first, "upstream_wait")
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["upstream_dispatches"], 1)
            second = maintenance.daily_tick(
                NOW, state_path=state_path, is_trading_day=lambda _d: True,
                chip_update=lambda: self.fail("must wait for Actions"),
                revenue_update=lambda: self.fail("must wait for Actions"),
                sender=lambda _card: True, clock=lambda: clock[0], upstream_gate=gate)
            self.assertEqual(second, "retry_wait")
            self.assertEqual(len([c for c in self.calls if c[0] == "POST"]), 1)

    def test_action_write_denial_has_safe_diagnostic(self):
        from urllib.error import HTTPError
        def denied(_request, timeout):
            raise HTTPError("https://api.github.com", 403, "denied", {}, None)
        with self.assertRaisesRegex(RuntimeError, "github_actions_write_required"):
            maintenance._github_request("POST", "https://api.github.com/test",
                                        "not-a-real-token", body={}, opener=denied)
        self.assertNotIn("not-a-real-token",
                         maintenance._safe_reason("github_actions_write_required"))

    def test_current_database_is_authoritative_after_state_loss(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "state.json"
            sends, gates = [], []
            summaries = {
                "chip": {"trade_date": DAY, "f10_coverage": {"symbols": 2, "complete": 2}},
                "revenue": {"data_updated_date": DAY, "symbols": 2, "updated": 2},
            }
            result = maintenance.daily_tick(
                NOW, state_path=state_path, is_trading_day=lambda _d: True,
                chip_update=lambda: self.fail("current chip snapshot must not be fetched"),
                revenue_update=lambda: self.fail("current revenue snapshot must not be fetched"),
                sender=lambda card: sends.append(card) or True,
                clock=lambda: 1000,
                upstream_gate=lambda *args: gates.append(args) or self.fail("must not dispatch"),
                current_data_reader=lambda module, _day: summaries[module],
            )
            self.assertEqual(result, "reported")
            self.assertEqual(len(sends), 1)
            self.assertEqual(gates, [])
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["modules"]["chip"]["status"], "done")
            self.assertEqual(persisted["modules"]["revenue"]["status"], "done")

    def test_only_missing_module_is_dispatched_and_synced(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "state.json"
            counts = {"chip": 0, "revenue": 0}
            gate_seen = []
            def gate(state, _local, _persist, eligible):
                gate_seen.append((state["modules"]["chip"]["status"],
                                  state["modules"]["revenue"]["status"], eligible))
                return {"ready": {"revenue"}, "waiting": False,
                        "reason": "workflow_success"}
            result = maintenance.daily_tick(
                NOW, state_path=state_path, is_trading_day=lambda _d: True,
                chip_update=lambda: counts.__setitem__("chip", counts["chip"] + 1),
                revenue_update=lambda: counts.__setitem__("revenue", counts["revenue"] + 1)
                                  or {"data_updated_date": DAY},
                sender=lambda _card: True, clock=lambda: 1000,
                upstream_gate=gate,
                current_data_reader=lambda module, _day: (
                    {"trade_date": DAY} if module == "chip" else None),
            )
            self.assertEqual(result, "reported")
            self.assertEqual(counts, {"chip": 0, "revenue": 1})
            self.assertEqual(gate_seen[0][0:2], ("done", "pending"))

    def test_unverified_previously_done_data_is_reopened_for_sync(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "state.json"
            state_path.write_text(json.dumps({
                "date": DAY, "modules": {
                    "chip": {"status": "done", "attempts": 0, "summary": {"old": True}},
                    "revenue": {"status": "done", "attempts": 0, "summary": {"old": True}},
                },
                "completion_report_status": "pending", "failure_report_status": "pending",
            }), encoding="utf-8")
            calls = []
            def gate(state, _local, _persist, _eligible):
                calls.append((state["modules"]["chip"]["status"],
                              state["modules"]["revenue"]["status"]))
                return {"ready": {"chip", "revenue"}, "waiting": False,
                        "reason": "workflow_success"}
            result = maintenance.daily_tick(
                NOW, state_path=state_path, is_trading_day=lambda _d: True,
                chip_update=lambda: {"trade_date": DAY},
                revenue_update=lambda: {"data_updated_date": DAY},
                sender=lambda _card: True, clock=lambda: 1000,
                upstream_gate=gate,
                current_data_reader=lambda _module, _day: None,
            )
            self.assertEqual(result, "reported")
            self.assertEqual(calls, [("pending", "pending")])

    def test_read_only_sqlite_summary_requires_full_current_f10_coverage(self):
        with tempfile.TemporaryDirectory() as temp:
            f10 = Path(temp) / "f10.sqlite3"
            db = Path(temp) / "latest.sqlite3"
            with sqlite3.connect(f10) as conn:
                conn.execute("CREATE TABLE member(symbol TEXT PRIMARY KEY)")
                conn.executemany("INSERT INTO member VALUES(?)", [("2330",), ("6166",)])
            conn.close()
            with sqlite3.connect(db) as conn:
                conn.execute("CREATE TABLE chip_concentration_latest (stock_id TEXT PRIMARY KEY, trade_date TEXT, concentration_1d REAL, concentration_3d REAL, concentration_5d REAL)")
                conn.executemany("INSERT INTO chip_concentration_latest VALUES(?,?,?,?,?)", [
                    ("2330", DAY, -1.0, 0.0, None), ("6166", DAY, 1.0, 2.0, 3.0)])
                conn.execute("CREATE TABLE stock_month_revenue_latest (stock_id TEXT PRIMARY KEY,revenue_period TEXT,revenue REAL,yoy_pct REAL,mom_pct REAL,first_observed_date TEXT,day_n INTEGER,data_updated_date TEXT,source TEXT)")
                conn.executemany("INSERT INTO stock_month_revenue_latest VALUES(?,?,?,?,?,?,?,?,?)", [
                    ("2330", "2026-10", 100.0, None, 2.0, DAY, 1, DAY, "official"),
                    ("6166", None, None, None, None, None, None, DAY, None)])
            conn.close()
            chip = maintenance._current_sync_summary(str(db), str(f10), "chip", DAY)
            revenue = maintenance._current_sync_summary(str(db), str(f10), "revenue", DAY)
            self.assertEqual(chip["f10_coverage"], {"symbols": 2, "complete": 1})
            self.assertEqual(revenue["symbols"], 2)
            self.assertEqual(revenue["updated"], 1)
            with sqlite3.connect(db) as conn:
                conn.execute("DELETE FROM chip_concentration_latest WHERE stock_id='6166'")
                conn.execute("UPDATE stock_month_revenue_latest SET data_updated_date='2026-12-08' WHERE stock_id='6166'")
            conn.close()
            self.assertIsNone(maintenance._current_sync_summary(str(db), str(f10), "chip", DAY))
            self.assertIsNone(maintenance._current_sync_summary(str(db), str(f10), "revenue", DAY))

    def test_upstream_cooldown_matches_five_minute_poll(self):
        self.assertEqual(maintenance.UPSTREAM_COOLDOWN_SECONDS, 300)

    def test_dispatch_budget_rolls_over_and_can_retry_after_failure(self):
        state = maintenance._initial(DAY)
        state["upstream_budget_started_at"] = int(NOW.timestamp())
        state["upstream_dispatches"] = maintenance.MAX_WORKFLOW_DISPATCHES
        state["upstream_reruns"] = {"chip": 3, "revenue": 3}
        first = maintenance.coordinate_upstream(
            state, DAY, "opaque", "owner/private", now=NOW,
            request_json=self.request())
        self.assertEqual(first["reason"], "retry_budget_cooldown")
        self.assertGreaterEqual(first["retry_after_seconds"], 3500)
        self.assertEqual([c for c in self.calls if c[0] == "POST"], [])

        later = NOW + timedelta(seconds=maintenance.UPSTREAM_RETRY_WINDOW_SECONDS + 1)
        second = maintenance.coordinate_upstream(
            state, DAY, "opaque", "owner/private", now=later,
            request_json=self.request())
        self.assertEqual(second["reason"], "workflow_dispatched")
        self.assertEqual(state["upstream_dispatches"], 1)
        self.assertEqual(state["upstream_reruns"], {"chip": 0, "revenue": 0})

    def test_exhausted_job_reruns_start_new_run_for_only_failed_module(self):
        state = maintenance._initial(DAY)
        state["modules"]["chip"].update(status="done", summary={"ok": True})
        state["upstream_reruns"]["revenue"] = maintenance.MAX_JOB_RERUNS
        state["upstream_budget_started_at"] = int(NOW.timestamp()) - 100
        jobs = [
            {"id": 41, "name": "chip", "conclusion": "success"},
            {"id": 42, "name": "revenue", "conclusion": "failure"},
        ]
        result = maintenance.coordinate_upstream(
            state, DAY, "opaque", "owner/private", now=NOW,
            request_json=self.request(runs=[_run("completed", "failure")], jobs=jobs))
        posts = [c for c in self.calls if c[0] == "POST"]
        self.assertEqual(result["reason"], "workflow_dispatched")
        self.assertEqual(posts[-1][2]["inputs"], {"run_chip": "false", "run_revenue": "true"})
        self.assertEqual(state["modules"]["chip"]["status"], "done")

    def test_successful_run_with_invalid_artifact_dispatches_only_rebuild(self):
        state = maintenance._initial(DAY)
        state["modules"]["chip"].update(status="done", summary={"ok": True})
        state["modules"]["revenue"].update(
            needs_upstream_refresh=True, producer_run_id=31, refresh_after_run_id=31)
        jobs = [
            {"id": 41, "name": "chip", "conclusion": "success"},
            {"id": 42, "name": "revenue", "conclusion": "success"},
        ]
        first = maintenance.coordinate_upstream(
            state, DAY, "opaque", "owner/private", now=NOW,
            request_json=self.request(runs=[_run("completed", "success")], jobs=jobs))
        posts = [c for c in self.calls if c[0] == "POST"]
        self.assertEqual(first["reason"], "workflow_dispatched")
        self.assertEqual(first["ready"], set())
        self.assertEqual(posts[0][2]["inputs"], {"run_chip": "false", "run_revenue": "true"})
        self.assertTrue(state["modules"]["revenue"]["needs_upstream_refresh"])
        self.assertEqual(state["modules"]["chip"]["status"], "done")

        new_run = dict(_run("completed", "success"), id=32)
        later = NOW + timedelta(seconds=maintenance.UPSTREAM_COOLDOWN_SECONDS)
        second = maintenance.coordinate_upstream(
            state, DAY, "opaque", "owner/private", now=later,
            request_json=self.request(runs=[new_run], jobs=jobs))
        self.assertEqual(second["ready"], {"revenue"})
        self.assertFalse(state["modules"]["revenue"].get("needs_upstream_refresh", False))

    def test_artifact_rejection_requests_refresh_but_sqlite_failure_does_not(self):
        from research.latest_market_data_v1 import LatestDataError
        from research.snowyowl_chip_artifact_transport_v1 import ArtifactTransportError
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "state.json"
            gate = lambda *_args: {"ready": {"chip", "revenue"}, "waiting": False,
                                   "reason": "workflow_success"}
            common = dict(
                now=NOW, state_path=state_path, is_trading_day=lambda _d: True,
                chip_update=lambda: {"trade_date": DAY},
                sender=lambda _card: True, clock=lambda: 1000,
                upstream_gate=gate,
            )
            def invalid_artifact():
                raise ArtifactTransportError("no_usable_artifact_found")
            maintenance.daily_tick(revenue_update=invalid_artifact, **common)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(state["modules"]["revenue"]["needs_upstream_refresh"])
            self.assertEqual(state["modules"]["revenue"]["last_error"], "artifact_missing")

            state_path.unlink()
            def sqlite_failure():
                raise LatestDataError("revenue_latest_sqlite_sync_failed")
            maintenance.daily_tick(revenue_update=sqlite_failure, **common)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertFalse(state["modules"]["revenue"].get("needs_upstream_refresh", False))
            self.assertEqual(state["modules"]["revenue"]["last_error"], "sqlite_sync_failed")

    def test_upstream_failures_count_unique_failed_attempts_and_can_recover(self):
        with tempfile.TemporaryDirectory() as temp:
            state_path = Path(temp) / "state.json"
            clock = [1000]
            sends = []
            state = maintenance._initial(DAY)
            state["upstream_failures"] = 4
            maintenance._save_atomic(state_path, state)
            def tick(gate):
                return maintenance.daily_tick(
                    NOW, state_path=state_path, is_trading_day=lambda _d: True,
                    chip_update=lambda: {"trade_date": DAY},
                    revenue_update=lambda: {"data_updated_date": DAY},
                    sender=lambda card: sends.append(card) or True,
                    clock=lambda: clock[0], upstream_gate=gate,
                )
            running = tick(lambda *_args: {"ready": set(), "waiting": True,
                                           "reason": "workflow_running"})
            self.assertEqual(running, "upstream_wait")
            self.assertEqual(json.loads(state_path.read_text())["upstream_failures"], 4)

            for attempt in range(1, maintenance.MAX_ATTEMPTS - 4 + 1):
                clock[0] += maintenance.UPSTREAM_COOLDOWN_SECONDS
                result = tick(lambda *_args, n=attempt: {
                    "ready": set(), "waiting": True, "reason": "failed_job_rerun",
                    "failure_id": f"31:{n}",
                })
            self.assertEqual(result, "failure_reported")
            failed_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(failed_state["failure_report_status"], "sent")
            clock[0] += maintenance.EXHAUSTED_COOLDOWN_SECONDS
            recovered = tick(lambda *_args: {"ready": {"chip", "revenue"},
                                             "waiting": False, "reason": "workflow_success"})
            self.assertEqual(recovered, "reported")
            complete = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(complete["completion_report_status"], "sent")
            self.assertEqual(len(sends), 2)


if __name__ == "__main__":
    unittest.main()
