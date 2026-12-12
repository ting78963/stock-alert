"""Prevent a LINE callback from pinning a retired Runner until cyclic GC."""
import gc
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import weakref

import production_worker_v2_shared_ws as worker


class RunnerCallbackGCTest(unittest.TestCase):
    def test_normal_and_startup_line_retire_without_cyclic_gc(self):
        refs, events, threads = {}, [], []
        day = '2026-12-11'

        class Runner:
            def __init__(self, sid, *args, on_line_sent, **kwargs):
                self.sid = sid
                self.lock = threading.Lock()
                self.retired = False
                self.on_line_sent = on_line_sent
                refs[sid] = weakref.ref(self)

            def rest_reconcile(self, reason):
                if self.sid == '9002':
                    self.emit()

            def emit(self):
                self.retired = True
                event = {'stock_id': self.sid, 'date': day, 'recognition_time': '09:12:00', 'line_sent': True}
                events.append(event)
                self.on_line_sent(None, 'P1', event)

        src = Path(worker.__file__)
        ns = {'__name__': 'offline_lifecycle', '__file__': str(src)}
        exec(compile(src.read_text(), str(src), 'exec'), ns)
        thread_type = threading.Thread

        def record_thread(*args, **kwargs):
            t = thread_type(*args, **kwargs)
            threads.append(t)
            return t

        def handoff(sid):
            return ns['launch_b']({'stock_id': sid, 'date': day, 'discovered_at': '09:01:02', 'source': 'SURGE'})

        gc_was_enabled = gc.isenabled()
        with tempfile.TemporaryDirectory() as tmp:
            ns.update(STATE_ROOT=Path(tmp), runner_module=lambda: {'Runner': Runner}, LINE_SEND=False,
                      b_time_expired=lambda: False, subscribe_symbol=lambda sid: None)
            gc.collect()
            gc.disable()
            try:
                with patch.object(threading, 'Thread', record_thread):
                    self.assertTrue(handoff('9001')['launched'])
                    refs['9001']().emit()
                    self.assertTrue(handoff('9001')['already_done'])
                    early = handoff('9002')
                    self.assertTrue(early['line_completed_during_startup'])
                    self.assertFalse(early['launched'])
                    self.assertTrue(handoff('9002')['already_done'])
                for t in threads:
                    t.join(2)
                    self.assertFalse(t.is_alive())
                self.assertEqual([e['stock_id'] for e in events], ['9001', '9002'])
                self.assertEqual(ns['_f14_done'], {day+'|9001', day+'|9002'})
                self.assertFalse(ns['_runners'])
                self.assertFalse(ns['_queues'])
                self.assertTrue(all(r() is None for r in refs.values()))
            finally:
                if gc_was_enabled:
                    gc.enable()
