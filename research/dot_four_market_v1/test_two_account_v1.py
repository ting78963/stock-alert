import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import forward
from ai_research_runner_v1 import Usage, quota_policy
from policy_close_v2 import CloseMarket
from two_account_forward_v1 import ActiveMarket, tick
import two_account_dashboard_v1 as dashboard
import two_account_live_gate_v1 as gate


class TwoAccountTests(unittest.TestCase):
    def test_quota_unknown_and_degradation(self):
        now = lambda: "2026-12-29T00:00:00+00:00"
        snap = dict(observed_at=now(), ordinary_usage_allowed=True, windows=[dict(used_percent=85)])
        self.assertEqual(quota_policy(None, "history", now), "UNKNOWN_LOCAL_BUDGET")
        self.assertEqual(quota_policy(snap, "history", now), "DEFER")
        self.assertEqual(quota_policy(snap, "intraday", now), "ALLOW")
        snap["windows"][0]["used_percent"] = 96
        self.assertEqual(quota_policy(snap, "intraday", now), "DEFER")

    def test_gate_excludes_missed_signals(self):
        with tempfile.TemporaryDirectory() as d:
            policy = Path(d) / "policy.json"
            policy.write_text("test", encoding="utf8")
            cutover = Path(d) / "cutover.json"
            with patch.object(gate.two, "verify_seal"):
                gate.create(cutover, policy)
            import json
            when = json.loads(cutover.read_text())["body"]["cutover_at"]
            with patch.object(forward, "surface_signals", return_value=[
                dict(received_at="2020-01-01T00:00:00+00:00"), dict(received_at=when)]):
                gate.install(cutover, policy)
                self.assertEqual(forward.surface_signals(), [dict(received_at=when)])

    def test_runtime_only_active_and_restores_globals(self):
        def fake_tick(*args):
            self.assertEqual(forward.ACCOUNTS, ("A2", "B2"))
            self.assertIs(forward.CloseMarket, ActiveMarket)
            return "OK"
        original = forward.ACCOUNTS
        with patch.object(forward, "tick", side_effect=fake_tick):
            self.assertEqual(tick("ledger", "surface", "inputs"), "OK")
        self.assertEqual(forward.ACCOUNTS, original)
        market = SimpleNamespace(ledgers={a: a for a in original})
        with patch.object(CloseMarket, "resume", return_value=market):
            self.assertEqual(set(ActiveMarket.resume("unused").ledgers), {"A2", "B2"})

    def test_dashboard_filters_retired(self):
        raw = dict(accounts={a: {} for a in ("A1", "A2", "B1", "B2")},
                   decisions=[dict(account=a) for a in ("A1", "A2", "B1", "B2")])
        with patch.object(dashboard, "original_snapshot", return_value=raw):
            result = dashboard.snapshot("unused", "forward")
        self.assertEqual(set(result["accounts"]), {"A2", "B2"})
        self.assertEqual([x["account"] for x in result["decisions"]], ["A2", "B2"])

    def test_budget_limits_and_actual_usage(self):
        with tempfile.TemporaryDirectory() as d:
            u = Usage(Path(d) / "usage.sqlite")
            try:
                u.reserve("one", "intraday", 20000, exploration=True)
                with self.assertRaises(ValueError):
                    u.reserve("two", "intraday", 13000, exploration=True)
                u.settle("one", 11000, {"test": True})
                u.reserve("two", "intraday", 13000, exploration=True)
                with self.assertRaises(ValueError):
                    u.reserve("three", "brief", 30001)
            finally:
                u.close()
