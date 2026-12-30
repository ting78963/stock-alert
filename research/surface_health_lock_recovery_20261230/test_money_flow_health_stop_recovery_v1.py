import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from money_flow_health_stop_recovery_v1 import recover, legacy_reason

OK = dict(instance_count=1, metric_age_seconds=5, error_matches=0)


class StopRecoveryTests(unittest.TestCase):
    def setup_stop(self, root, **extra):
        row = dict(at="2026-12-29T05:29:50+00:00", reason="worker_health_unsafe",
                   health_reason="worker_error_log")
        row.update(extra)
        (root / "emergency.stop").write_text(json.dumps(row), encoding="utf8")

    def test_three_fresh_checks_archive_once(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); self.setup_stop(root)
            events, waits = [], []
            self.assertTrue(recover(root, health=lambda: OK, guard=lambda: None,
                emit=lambda _, event, **kw: events.append(event), sleep=waits.append))
            self.assertEqual(waits, [30, 30])
            self.assertFalse((root / "emergency.stop").exists())
            self.assertEqual(len(list(root.glob("emergency.stop.archived-*"))), 1)
            self.assertEqual(events.count("health_check_passed"), 3)

    def test_failure_resets_streak(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); self.setup_stop(root)
            values = iter([OK, {}, OK, OK, OK])
            events = []
            self.assertTrue(recover(root, health=lambda: next(values), guard=lambda: None,
                emit=lambda _, event, **kw: events.append(event), sleep=lambda _: None))
            self.assertEqual(events.count("health_check_failed"), 1)
            self.assertEqual(events.count("health_check_passed"), 4)

    def test_persistent_failure_keeps_lock(self):
        class EndWait(BaseException): pass
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); self.setup_stop(root)
            def fail(): raise OSError()
            def wait(_): raise EndWait()
            with self.assertRaises(EndWait):
                recover(root, health=fail, guard=lambda: None, emit=lambda *a, **k: None, sleep=wait)
            self.assertTrue((root / "emergency.stop").exists())

    def test_manual_auth_and_429_never_release(self):
        for reason, detail in (("provider_http_401", None), ("provider_http_403", None),
                               ("worker_health_unsafe", "monitor_http_401"),
                               ("worker_health_unsafe", "production_intraday_429"),
                               ("ledger_unverified", None)):
            with self.subTest(reason=reason, detail=detail), tempfile.TemporaryDirectory() as d:
                root = Path(d); self.setup_stop(root, reason=reason, health_reason=detail)
                self.assertFalse(recover(root, health=lambda: self.fail("unexpected check"),
                    guard=lambda: None, emit=lambda *a, **k: None, sleep=lambda _: None))
                self.assertTrue((root / "emergency.stop").exists())

    def test_changed_stop_or_guard_prevents_release(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); self.setup_stop(root)
            def change():
                self.setup_stop(root, reason="manual_stop")
                return OK
            self.assertFalse(recover(root, health=change, guard=lambda: None,
                emit=lambda *a, **k: None, sleep=lambda _: None))
            self.assertIn("manual_stop", (root / "emergency.stop").read_text())
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); self.setup_stop(root)
            def guard(): raise ValueError("manual_stop")
            with self.assertRaisesRegex(ValueError, "manual_stop"):
                recover(root, health=lambda: OK, guard=guard, emit=lambda *a, **k: None)
            self.assertTrue((root / "emergency.stop").exists())

    def test_legacy_requires_matching_audit(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            stop = dict(at="2026-12-29T05:29:50+00:00", reason="worker_health_unsafe")
            self.assertIsNone(legacy_reason(root, stop))
            folder = root / "days" / "20261229"; folder.mkdir(parents=True)
            audit = folder / "usage-2026-12-29.jsonl"
            audit.write_text(json.dumps(dict(event="worker_health_failure", hard=True,
                reason="worker_error_log", at=stop["at"])) + "\n", encoding="utf8")
            self.assertEqual(legacy_reason(root, stop), "worker_error_log")


if __name__ == "__main__": unittest.main()
