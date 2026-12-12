"""Offline lifecycle regression tests for the production shared WS entrypoints."""
import json
import queue
import threading
import unittest
from unittest.mock import patch

import production_worker_v2_shared_ws as w


class Socket:
    def __init__(self):
        self.sent = []

    def send(self, payload):
        assert not w._lock._is_owned(), "socket I/O must not hold lifecycle lock"
        self.sent.append(json.loads(payload))


class Runner:
    retired = False

    def __init__(self):
        self.lock = threading.Lock()

    def merge(self, *args):
        raise RuntimeError("synthetic runner failure")


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.reset()
        self.app = self.connect()

    def reset(self):
        w._runners.clear()
        w._queues.clear()
        w._launching.clear()
        w._last_ws_minute.clear()
        w._last_ws_fingerprint.clear()
        w._last_overflow_log.clear()
        w._ws_app = w._ws_epoch_app = None
        w._ws_ready = False
        w._ws_subscriptions.reset()
        self.drain()

    def tearDown(self):
        self.reset()

    def drain(self):
        while w.drain_ws_control_once():
            pass

    def emit(self, event, data=None, app=None):
        w.route_message(json.dumps({"event": event, "data": data}), app or self.app)

    def connect(self):
        app = Socket()
        w._ws_app = app
        w._ws_ready = False
        self.emit("authenticated", app=app)
        return app

    def add(self, symbol, day="2026-12-11"):
        k = w.key(day, symbol)
        w._runners[k] = Runner()
        w._queues[k] = queue.Queue()
        w.subscribe_symbol(symbol)
        return k

    @staticmethod
    def row(symbol, server_id):
        return {"id": server_id, "channel": "candles", "symbol": symbol}

    def events(self):
        return [item["event"] for item in self.app.sent]

    def due(self, pending):
        w.maintain_ws_subscriptions(now=max(pending.values()) + 11)
        self.drain()

    def test_01_retire_with_ack_once_and_clear_queue(self):
        k = self.add("2330")
        a = self.row("2330", "server-01")
        q = w._queues[k]
        q.put({"volume": 123})
        self.drain()
        self.emit("subscribed", a)
        self.assertEqual(self.events(), ["subscribe"])
        w.retire_runner(k)
        w.retire_runner(k)
        self.assertEqual(self.events(), ["subscribe"])
        self.assertNotIn(k, w._queues)
        self.assertIsNone(q.get_nowait())
        q.task_done()
        self.assertEqual(q.unfinished_tasks, 0)
        self.drain()
        self.assertEqual(self.app.sent[-1], {"event": "unsubscribe", "data": {"id": "server-01"}})
        self.emit("unsubscribed", a)
        self.emit("unsubscribed", a)
        self.emit("subscribed", a)
        self.drain()
        self.assertEqual(self.events(), ["subscribe", "unsubscribe"])
        self.assertFalse(w._ws_subscriptions.remote)

    def test_02_late_ack_after_retirement(self):
        k = self.add("2330")
        self.drain()
        w.retire_runner(k)
        self.drain()
        self.assertEqual(self.events(), ["subscribe"])
        self.emit("subscribed", [self.row("2330", "late-id")])
        self.drain()
        self.assertEqual(self.app.sent[-1], {"event": "unsubscribe", "data": {"id": "late-id"}})

    def test_03_reconcile_failed_unsubscribe_without_touching_other_runner(self):
        k = self.add("2330")
        self.add("2317")
        self.drain()
        a, b = self.row("2330", "A"), self.row("2317", "B")
        self.emit("subscribed", [a, b])
        w.retire_runner(k)
        self.drain()
        self.emit("error", {"message": "uncorrelated failure"})
        self.assertEqual(self.events(), ["subscribe", "subscribe", "unsubscribe"])
        self.due(w._ws_subscriptions.stopping)
        self.assertEqual(self.app.sent[-1], {"event": "subscriptions"})
        self.emit("subscriptions", [a, b])
        self.drain()
        self.assertEqual(self.app.sent[-1], {"event": "unsubscribe", "data": {"id": "A"}})
        self.emit("unsubscribed", a)
        self.assertEqual(w._ws_subscriptions.remote, {"2317": {"B"}})

    def test_04_ack_lost_but_remote_absent(self):
        k = self.add("2330")
        self.drain()
        self.emit("subscribed", self.row("2330", "A"))
        w.retire_runner(k)
        self.drain()
        self.due(w._ws_subscriptions.stopping)
        self.emit("subscriptions", [])
        self.drain()
        self.assertEqual(self.events(), ["subscribe", "unsubscribe", "subscriptions"])
        self.assertFalse(w._ws_subscriptions.stopping)

    def test_05_failed_subscribe_reconciles_before_retry(self):
        self.add("2330")
        self.drain()
        self.emit("error", {"message": "Subscription limit exceeded"})
        self.due(w._ws_subscriptions.starting)
        self.emit("subscriptions", [])
        self.drain()
        self.assertEqual(self.events(), ["subscribe", "subscriptions", "subscribe"])
        self.emit("subscribed", self.row("2330", "A"))
        self.assertFalse(w._ws_subscriptions.starting)

    def test_06_replacement_waits_for_previous_id(self):
        k = self.add("2330")
        self.drain()
        a = self.row("2330", "old")
        self.emit("subscribed", a)
        w.retire_runner(k)
        self.add("2330")
        self.drain()
        self.assertEqual(self.events(), ["subscribe", "unsubscribe"])
        self.due(w._ws_subscriptions.stopping)
        self.emit("subscriptions", [a])
        self.drain()
        self.assertEqual(self.app.sent[-1], {"event": "unsubscribe", "data": {"id": "old"}})
        self.emit("unsubscribed", a)
        self.drain()
        self.emit("subscribed", self.row("2330", "new"))
        self.emit("unsubscribed", a)
        self.emit("subscribed", a)
        self.drain()
        self.assertEqual(w._ws_subscriptions.remote, {"2330": {"new"}})

    def test_07_old_socket_packets_commands_and_acks_ignored(self):
        k = self.add("2330")
        self.drain()
        old = self.app
        self.emit("subscribed", self.row("2330", "same-id"))
        w.retire_runner(k)
        self.add("2317")
        self.app = self.connect()
        self.drain()
        self.emit("subscribed", self.row("2317", "same-id"))
        self.emit("unsubscribed", self.row("2330", "same-id"), app=old)
        self.drain()
        self.assertEqual(self.events(), ["subscribe"])
        self.assertEqual(w._ws_subscriptions.remote, {"2317": {"same-id"}})
        self.assertEqual(len(old.sent), 1)

    def test_08_worker_failure_cleans_queue_and_remote(self):
        k = self.add("2330")
        self.drain()
        self.emit("subscribed", self.row("2330", "A"))
        r, q = w._runners[k], w._queues[k]
        q.put({"minute": "09:12:00"})
        q.put({"minute": "09:13:00"})
        with patch.object(w, "b_time_expired", return_value=False):
            w.worker_loop(k, r, q)
        self.assertEqual(q.unfinished_tasks, 0)
        self.assertTrue(q.empty())
        self.assertTrue(r.retired)
        self.assertNotIn(k, w._runners)
        self.assertNotIn(k, w._queues)
        self.drain()
        self.assertEqual(self.app.sent[-1], {"event": "unsubscribe", "data": {"id": "A"}})

    def test_09_duplicate_retire_does_not_unsubscribe_shared_active_symbol(self):
        k = self.add("2330", "2026-12-10")
        alive = self.add("2330")
        self.drain()
        self.emit("subscribed", self.row("2330", "A"))
        w.retire_runner(k)
        w.retire_runner(k)
        self.drain()
        self.assertEqual(self.events(), ["subscribe"])
        self.assertIn(alive, w._runners)
        w.retire_runner(alive)
        self.drain()
        self.assertEqual(self.events(), ["subscribe", "unsubscribe"])

    def test_10_retired_data_never_queued_and_other_symbol_continues(self):
        gone = self.add("2330")
        live = self.add("2317")
        self.drain()
        self.emit("subscribed", [self.row("2330", "A"), self.row("2317", "B")])
        q_gone = w._queues[gone]
        w.retire_runner(gone)
        with patch.object(w, "b_time_expired", return_value=False):
            for sym in ("2330", "2317"):
                self.emit("data", dict(symbol=sym, date="2026-12-11T09:01:00+08:00",
                                       open=10, high=11, low=9, close=10.5, volume=1))
        self.assertIsNone(q_gone.get_nowait())
        self.assertTrue(q_gone.empty())
        self.assertEqual(w._queues[live].get_nowait()["stock_id"], "2317")


    def test_11_queued_retry_is_invalidated_by_late_ack(self):
        k = self.add("2330")
        self.drain()
        a = self.row("2330", "A")
        self.emit("subscribed", a)
        w.retire_runner(k)
        self.drain()
        self.due(w._ws_subscriptions.stopping)
        self.emit("subscriptions", [a])  # queues a retry
        self.emit("unsubscribed", a)     # late ACK of the original command
        self.drain()
        self.assertEqual(self.events(), ["subscribe", "unsubscribe", "subscriptions"])


if __name__ == "__main__":
    unittest.main()
