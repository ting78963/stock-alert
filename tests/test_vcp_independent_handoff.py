import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sys
import types

# Offline B test: replace unrelated market calendar / group watcher integrations.
gate = types.ModuleType("twse_session_gate_v1")
gate.is_scheduled_open = lambda day: True
group = types.ModuleType("group_limit_up")
group.monitor_loop = lambda *args, **kwargs: None
sys.modules["twse_session_gate_v1"] = gate
sys.modules["group_limit_up"] = group

import fugle_a_scanner_v2_4 as a
import production_worker_v2_shared_ws as b


class VcpIndependentHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = patch.object(b, "STATE_ROOT", Path(self.tmp.name))
        self.state.start()
        self.addCleanup(self.state.stop)
        # Existing send/dedupe cases explicitly exercise the opt-in path.
        flag = patch.object(b, "VCP_BREAKOUT_LINE_ENABLED", True)
        flag.start()
        self.addCleanup(flag.stop)
        self.day = "2026-11-10"
        self.payload = {
            "stock_id": "3141", "date": self.day, "discovered_at": "10:20:00",
            "source": "VCP", "name": "TEST", "vol_ratio": 2.0, "change_pct": 3.0,
            "vcp": {"pivot": 100.0, "price": 101.0, "volume_zhang": 1200, "recognition_time": "10:20:00"},
        }

    def test_muted_vcp_is_acknowledged_and_persisted_without_sending(self):
        root = Path(self.tmp.name)
        key = b.key(self.day, "3141")
        with (patch.object(b, "VCP_BREAKOUT_LINE_ENABLED", False),
              patch.object(b, "LINE_SEND", True),
              patch("a_vcp_line_notify_v1.notify_once") as send,
              patch.object(b, "runner_module") as runner,
              patch.object(b, "f14_ensure_day") as f14):
            result = b.launch_b(self.payload)
            self.assertTrue(result["ok"])
            self.assertTrue(result["launched"])
            self.assertTrue(result["vcp_notification_suppressed"])
            self.assertFalse(result["vcp_flex_sent"])
            self.assertTrue(b.launch_b(self.payload)["duplicate"])
            send.assert_not_called()
            runner.assert_not_called()
            f14.assert_not_called()
        self.assertFalse((root / "vcp_b_line" / f"{self.day}.json").exists())
        import f15_eod_signal_report as f15
        with patch.object(f15, "VCP_EVENTS", root / "vcp_b_line"):
            self.assertEqual(f15.load_vcp_events(self.day), [])
        path = root / "vcp_breakout_suppressed" / f"{self.day}.json"
        event = json.loads(path.read_text(encoding="utf-8"))[key]
        self.assertEqual(event["schema"], "vcp_breakout_observation_v1")
        self.assertEqual(event["notification_status"], "suppressed")
        self.assertFalse(event["line_sent"])
        self.assertEqual(event["pivot"], 100.0)
        self.assertEqual(event["recognition_price"], 101.0)
        self.assertEqual(event["recognition_volume_zhang"], 1200)
        self.assertEqual(event["recognition_time"], "10:20:00")
        # Re-enabling later must not replay previously muted signals.
        with patch("a_vcp_line_notify_v1.notify_once") as send:
            self.assertTrue(b.launch_b(self.payload)["duplicate"])
            send.assert_not_called()

    def test_muted_invalid_breakout_is_not_archived_or_sent(self):
        invalid = dict(self.payload, vcp=dict(self.payload["vcp"], price=99.0))
        with (patch.object(b, "VCP_BREAKOUT_LINE_ENABLED", False),
              patch("a_vcp_line_notify_v1.notify_once") as send):
            with self.assertRaises(ValueError):
                b.launch_b(invalid)
            send.assert_not_called()
        self.assertFalse((Path(self.tmp.name) / "vcp_breakout_suppressed").exists())

    def test_muted_vcp_does_not_block_regular_b_handoff(self):
        scanner = a.Scanner.__new__(a.Scanner)
        scanner.state = {"discovered": {}}
        scanner.layered_a_enabled = True
        scanner.bridge_send = lambda payload: {"http_status": 200, "body": b.launch_b(payload)}
        b.f14_bootstrap(self.day)
        class FakeRunner:
            def __init__(self, *args, **kwargs):
                import threading
                self.lock = threading.RLock()
                self.retired = False
                self.line_send = kwargs["line_send"]
            def rest_reconcile(self, *args): pass
        hit = {"code": "3141", "source": "VCP", "name": "TEST",
               "volRatio": 2.0, "chgPct": 3.0, "vcp": self.payload["vcp"]}
        try:
            with (patch.object(b, "VCP_BREAKOUT_LINE_ENABLED", False),
                  patch.object(b, "LINE_SEND", True),
                  patch.object(b, "runner_module", return_value={"Runner": FakeRunner}),
                  patch.object(b, "subscribe_symbol"), patch.object(b, "worker_loop"),
                  patch.object(b, "b_time_expired", return_value=False),
                  patch("a_vcp_line_notify_v1.notify_once") as send,
                  patch.object(a, "save_json_atomic"), patch.object(a, "append_event")):
                self.assertTrue(scanner.handoff_hit(hit, self.day))
                self.assertFalse(scanner.handoff_hit(hit, self.day))
                self.assertTrue(scanner.handoff_hit(dict(hit, source="SURGE"), self.day))
                self.assertTrue(b._runners[b.key(self.day, "3141")].line_send)
                send.assert_not_called()
        finally:
            b._runners.clear(); b._queues.clear(); b._launching.clear()

    def test_suppressed_write_failure_remains_retryable(self):
        with (patch.object(b, "VCP_BREAKOUT_LINE_ENABLED", False),
              patch.object(b, "_atomic_json", side_effect=OSError("disk failure")),
              patch("a_vcp_line_notify_v1.notify_once") as send):
            with self.assertRaises(OSError):
                b.launch_b(self.payload)
            send.assert_not_called()
        with (patch.object(b, "VCP_BREAKOUT_LINE_ENABLED", False),
              patch("a_vcp_line_notify_v1.notify_once") as send):
            self.assertTrue(b.launch_b(self.payload)["vcp_notification_suppressed"])
            send.assert_not_called()

    def test_surge_first_then_vcp_and_dedupe(self):
        b.f14_bootstrap(self.day)
        with patch.object(b, "runner_module") as runner, patch.object(b, "subscribe_symbol"), patch.object(b, "worker_loop"), patch.object(b, "b_time_expired", return_value=False), patch.object(b, "LINE_SEND", True), patch("a_vcp_line_notify_v1.notify_once") as send:
            class FakeRunner:
                def __init__(self, *args, **kwargs):
                    import threading
                    self.lock = threading.RLock()
                    self.retired = False
                def rest_reconcile(self, *args): pass
            runner.return_value = {"Runner": FakeRunner}
            surge = dict(self.payload, source="SURGE")
            surge.pop("vcp")
            self.assertTrue(b.launch_b(surge)["launched"])
            def record(event, sent):
                sent[event["date"] + "|" + event["stock_id"]] = True
                return True
            send.side_effect = record
            self.assertTrue(b.launch_b(self.payload)["vcp_flex_sent"])
            self.assertTrue(b.launch_b(self.payload)["duplicate"])
            self.assertEqual(send.call_count, 1)
            self.assertEqual(len(b._runners), 1)
            b._runners.clear(); b._queues.clear(); b._launching.clear()

    def test_vcp_first_then_surge(self):
        b.f14_bootstrap(self.day)
        with patch.object(b, "LINE_SEND", True), patch("a_vcp_line_notify_v1.notify_once") as send, patch.object(b, "runner_module") as runner, patch.object(b, "subscribe_symbol"), patch.object(b, "worker_loop"), patch.object(b, "b_time_expired", return_value=False):
            send.side_effect = lambda event, sent: (sent.update({event["date"] + "|" + event["stock_id"]: True}) or True)
            self.assertTrue(b.launch_b(self.payload)["vcp_flex_sent"])
            class FakeRunner:
                def __init__(self, *args, **kwargs):
                    import threading
                    self.lock = threading.RLock()
                    self.retired = False
                def rest_reconcile(self, *args): pass
            runner.return_value = {"Runner": FakeRunner}
            surge = dict(self.payload, source="SURGE")
            surge.pop("vcp")
            self.assertTrue(b.launch_b(surge)["launched"])
            b._runners.clear(); b._queues.clear(); b._launching.clear()

    def test_below_pivot_rejected_without_line(self):
        payload = dict(self.payload, vcp=dict(self.payload["vcp"], price=99.0))
        with patch.object(b, "LINE_SEND", True), patch("a_vcp_line_notify_v1.notify_once") as send:
            with self.assertRaises(ValueError):
                b.launch_b(payload)
            send.assert_not_called()

    def test_failure_retry_and_restart_dedupe(self):
        with patch.object(b, "LINE_SEND", True), patch("a_vcp_line_notify_v1.notify_once") as send:
            def send_once(event, sent):
                if send.call_count == 1:
                    raise RuntimeError("network")
                sent[event["date"] + "|" + event["stock_id"]] = True
                return True
            send.side_effect = send_once
            with self.assertRaises(RuntimeError):
                b.launch_b(self.payload)
            self.assertTrue(b.launch_b(self.payload)["vcp_flex_sent"])
            self.assertTrue(b.launch_b(self.payload)["duplicate"])
            self.assertEqual(send.call_count, 2)

    def test_successful_vcp_receipt_persists_full_event(self):
        root = Path(self.tmp.name) / "vcp"
        with (patch.object(b, "STATE_ROOT", root), patch.object(b, "LINE_SEND", True),
              patch("a_vcp_line_notify_v1.notify_once", side_effect=lambda event, sent: (sent.update({b.key(self.day,"3141"):True}) or True))):
            result = b.launch_b(self.payload)
        self.assertTrue(result["vcp_flex_sent"])
        saved = json.loads((root / "vcp_b_line" / f"{self.day}.json").read_text(encoding="utf-8"))
        event = saved[self.day + "|3141"]
        self.assertEqual(event["schema"], "vcp_signal_event_v1")
        self.assertEqual(event["stock_id"], "3141")
        self.assertEqual(event["stock_name"], "TEST")
        self.assertEqual(event["date"], self.day)
        self.assertEqual(event["recognition_time"], "10:20:00")
        self.assertEqual(event["pivot"], 100.0)
        self.assertEqual(event["price"], 101.0)
        self.assertEqual(event["recognition_price"], 101.0)
        self.assertEqual(event["volume_zhang"], 1200)
        self.assertEqual(event["recognition_volume_zhang"], 1200)
        self.assertTrue(event["line_sent"])
        self.assertTrue(event["line_success_time_known"])

    def test_legacy_success_receipt_is_not_fabricated_into_event(self):
        root = Path(self.tmp.name) / "vcp"
        target = root / "vcp_b_line" / f"{self.day}.json"
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps({self.day + "|3141": True}), encoding="utf-8")
        with (patch.object(b, "STATE_ROOT", root), patch.object(b, "LINE_SEND", True),
              patch("a_vcp_line_notify_v1.notify_once") as send):
            result = b.launch_b(self.payload)
        send.assert_not_called()
        self.assertTrue(result["duplicate"])
        self.assertTrue(json.loads(target.read_text(encoding="utf-8"))[self.day + "|3141"])

    def test_a_vcp_first_does_not_consume_surge(self):
        scanner = a.Scanner.__new__(a.Scanner)
        scanner.state = {"discovered": {}}
        scanner.layered_a_enabled = True
        scanner.bridge_url = "mock://b"
        sources = []
        def bridge(payload):
            sources.append(payload["source"])
            return {"http_status": 200, "body": {"ok": True, "key": payload["date"] + "|" + payload["stock_id"], "launched": True}}
        scanner.bridge_send = bridge
        vcp = {"code": "3141", "source": "VCP", "name": "TEST", "volRatio": 2.0, "chgPct": 3.0, "vcp": self.payload["vcp"]}
        surge = dict(vcp, source="SURGE")
        with patch.object(a, "save_json_atomic"), patch.object(a, "append_event"):
            self.assertTrue(scanner.handoff_hit(vcp, self.day))
            self.assertTrue(scanner.handoff_hit(surge, self.day))
            self.assertFalse(scanner.handoff_hit(vcp, self.day))
            self.assertFalse(scanner.handoff_hit(surge, self.day))
        self.assertEqual(sources, ["VCP", "SURGE"])

    def test_a_vcp_handoff_has_no_800_lot_gate(self):
        scanner = a.Scanner.__new__(a.Scanner)
        scanner.state = {"discovered": {}}
        scanner.layered_a_enabled = True
        scanner.bridge_url = "mock://b"
        from unittest.mock import Mock
        scanner.bridge_send = Mock(return_value={"http_status":200,"body":{"ok":True,"key":self.day+"|3141","launched":True}})
        hit = {"code":"3141","source":"VCP","name":"TEST","volRatio":2.0,"chgPct":3.0}
        with patch.object(a,"save_json_atomic"), patch.object(a,"append_event"):
            for volume,expected in ((500,True),(799,True),(800,True),(801,True)):
                hit["vcp"] = dict(self.payload["vcp"],volume_zhang=volume)
                self.assertEqual(scanner.handoff_hit(hit,self.day),expected)
                scanner.state.setdefault("vcp_handed",{}).setdefault(self.day,{}).pop("3141",None)
            self.assertEqual(scanner.bridge_send.call_count,4)
            self.assertEqual(scanner.bridge_send.call_args.args[0]["vcp"]["volume_zhang"],801)

    def test_a_handoff_dedupe_independent_of_surge(self):
        scanner = a.Scanner.__new__(a.Scanner)
        scanner.state = {"discovered": {}}
        scanner.layered_a_enabled = True
        scanner.bridge_url = "mock://b"
        scanner.bridge_send = lambda p: {"http_status": 200, "body": {"ok": True, "key": p["date"] + "|" + p["stock_id"], "launched": True}}
        hit = {"code": "3141", "source": "SURGE", "name": "TEST", "volRatio": 2.0, "chgPct": 3.0}
        vcp = dict(hit, source="VCP", vcp=self.payload["vcp"])
        with patch.object(a, "save_json_atomic"), patch.object(a, "append_event"):
            self.assertTrue(scanner.handoff_hit(hit, self.day))
            self.assertTrue(scanner.handoff_hit(vcp, self.day))
            self.assertFalse(scanner.handoff_hit(vcp, self.day))


if __name__ == "__main__":
    unittest.main()
