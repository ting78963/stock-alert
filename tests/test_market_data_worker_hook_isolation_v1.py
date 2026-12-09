from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from research.monthly_maintenance_report_v1 import enabled_worker_tick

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


if __name__ == "__main__":
    unittest.main()
