import json
import io
import tempfile
import threading
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from b_trend_recognition_report_v1 import (
    _day_state_path,
    build_report_flex,
    classify_active_runners,
    dispatch_due_reports,
    is_normal_trading_time,
    record_acceptance,
)
import production_worker_v2_shared_ws as worker

TPE = ZoneInfo("Asia/Taipei")


class FakeRunner:
    def __init__(self, sid, day="2026-12-01", source="FLOW", retired=False):
        self.lock = threading.RLock()
        self.date = day
        self.retired = retired
        self.stock_name = "測試股" + sid
        self.recognition_source = source
        self.rows = {"10:00:00": {
            "date": day, "stock_id": sid, "minute": "10:00:00",
            "open": 10, "high": 11, "low": 9, "close": 10, "volume": 100,
        }}


class AcceptanceLedgerTests(unittest.TestCase):
    def test_10_20_30_triggers_once_for_distinct_stock_day(self):
        with tempfile.TemporaryDirectory() as root:
            now = datetime(2026, 12, 1, 10, 0, tzinfo=TPE)
            for n in range(1, 31):
                result = record_acceptance(root, "2026-12-01", str(n), f"N{n}", "SURGE", now=now)
                self.assertTrue(result["new"])
                self.assertEqual(result["milestone"], str(n) if n in (10, 20, 30) else None)
            duplicate = record_acceptance(root, "2026-12-01", "10", "duplicate", "FLOW", now=now)
            self.assertFalse(duplicate["new"])
            self.assertEqual(duplicate["count"], 30)
            state = json.loads(_day_state_path(root, "2026-12-01").read_text(encoding="utf-8"))
            self.assertEqual(set(state["milestones"]), {"10", "20", "30"})

    def test_day_rollover_and_restart_preserve_daily_dedupe(self):
        with tempfile.TemporaryDirectory() as root:
            now = datetime(2026, 12, 1, 10, 0, tzinfo=TPE)
            record_acceptance(root, "2026-12-01", "2330", "台積電", "FLOW", now=now)
            # Simulate a new process: the next call reads the persisted daily file.
            repeated = record_acceptance(root, "2026-12-01", "2330", "台積電", "VCP", now=now)
            next_day = record_acceptance(root, "2026-12-02", "2330", "台積電", "VCP",
                                         now=datetime(2026, 12, 2, 10, 0, tzinfo=TPE))
            self.assertFalse(repeated["new"])
            self.assertEqual(repeated["count"], 1)
            self.assertTrue(next_day["new"])
            self.assertEqual(next_day["count"], 1)

    def test_non_session_threshold_is_suppressed_not_sent(self):
        with tempfile.TemporaryDirectory() as root:
            now = datetime(2026, 12, 1, 8, 59, tzinfo=TPE)
            for n in range(10):
                result = record_acceptance(root, "2026-12-01", str(n + 1), "N", "FLOW", now=now)
            self.assertEqual(result["milestone"], "10")
            self.assertFalse(is_normal_trading_time(now))
            state = json.loads(_day_state_path(root, "2026-12-01").read_text(encoding="utf-8"))
            self.assertEqual(state["milestones"]["10"]["status"], "SUPPRESSED_OUTSIDE_SESSION")

    def test_legacy_seed_and_three_routes_share_one_stock_day_identity(self):
        with tempfile.TemporaryDirectory() as root:
            now = datetime(2026, 12, 1, 10, 0, tzinfo=TPE)
            first = record_acceptance(root, "2026-12-01", "2330", "台積電", "VCP",
                                      now=now, seed_records=[{
                                          "stock_id": "2330", "source": "FLOW",
                                          "name": "台積電", "evidence": "legacy_runner_files",
                                      }, {"stock_id": "2317", "source": "SURGE"}])
            second = record_acceptance(root, "2026-12-01", "2330", "台積電", "SURGE", now=now)
            state = json.loads(_day_state_path(root, "2026-12-01").read_text(encoding="utf-8"))
            self.assertTrue(first["new"])
            self.assertFalse(second["new"])
            self.assertEqual(first["count"], 2)
            self.assertEqual(state["accepted"]["2330"]["source"], "VCP")


class WorkerHookTests(unittest.TestCase):
    def setUp(self):
        worker._runners.clear()
        worker._queues.clear()
        worker._launching.clear()
        worker._f14_done.clear()

    def tearDown(self):
        worker._runners.clear()
        worker._queues.clear()
        worker._launching.clear()
        worker._f14_done.clear()

    def test_worker_records_only_new_successful_runner_acceptance(self):
        class Runner:
            def __init__(self, *args, **kwargs):
                self.retired = False
                self.lock = threading.RLock()
                self.rows = {}
                self.date = args[1]
                self.stock_name = kwargs.get("stock_name")
                self.recognition_source = kwargs.get("recognition_source")

            def rest_reconcile(self, label):
                return None

        payload = {"stock_id": "2330", "date": "2026-12-01",
                   "discovered_at": "10:01:00", "name": "台積電", "source": "SURGE"}
        with mock.patch.object(worker, "f14_ensure_day"), \
             mock.patch.object(worker, "runner_module", return_value={"Runner": Runner}), \
             mock.patch.object(worker, "subscribe_symbol"), \
             mock.patch.object(worker, "worker_loop"), \
             mock.patch.object(worker, "b_time_expired", return_value=False), \
             mock.patch.object(worker, "_record_b_trend_acceptance") as record:
            first = worker.launch_b(payload)
            duplicate = worker.launch_b(payload)
        self.assertTrue(first["launched"])
        self.assertTrue(duplicate["duplicate"])
        record.assert_called_once()
        self.assertEqual(record.call_args.args[0]["source"], "SURGE")

    def test_worker_vcp_receipt_is_counted_only_after_success_and_once(self):
        with tempfile.TemporaryDirectory() as root:
            payload = {"stock_id": "3141", "date": "2026-12-01",
                       "discovered_at": "10:01:00", "name": "VCP測試", "source": "VCP",
                       "vcp": {"pivot": 100, "price": 101, "volume_zhang": 800,
                               "recognition_time": "10:01:00"}}

            def accept(event, sent):
                sent[event["date"] + "|" + event["stock_id"]] = True
                return True

            with mock.patch.object(worker, "STATE_ROOT", Path(root)), \
                 mock.patch.object(worker, "LINE_SEND", True), \
                 mock.patch("a_vcp_line_notify_v1.notify_once", side_effect=accept), \
                 mock.patch.object(worker, "_record_b_trend_acceptance") as record:
                first = worker.launch_b(payload)
                duplicate = worker.launch_b(payload)
            self.assertTrue(first["vcp_flex_sent"])
            self.assertTrue(duplicate["duplicate"])
            record.assert_called_once()
            self.assertEqual(record.call_args.args[0]["source"], "VCP")

    def test_http_reply_is_flushed_before_report_dispatch(self):
        handler = object.__new__(worker.Handler)
        handler.path = "/discovery"
        handler.headers = {"Content-Length": "2"}
        handler.rfile = io.BytesIO(b"{}")
        order = []
        handler.wfile = type("Writer", (), {"flush": lambda self: order.append("flush")})()
        handler.sendj = lambda status, result: order.append("response")
        with mock.patch.object(worker, "launch_b", return_value={
                 "ok": True, "launched": True, "key": "2026-12-01|2330"}), \
             mock.patch.object(worker, "_dispatch_b_trend_report",
                                        side_effect=lambda day: order.append("report")):
            handler.do_POST()
        self.assertEqual(order, ["response", "flush", "report"])


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 10, 30, tzinfo=TPE)

    def test_quality_groups_use_four_core_only_and_keep_source(self):
        runners = [(sid, FakeRunner(sid, source=src)) for sid, src in (
            ("0001", "VCP"), ("0002", "SURGE"), ("0003", "FLOW"), ("0004", "FLOW"),
        )]

        def evaluate(sid, day, minutes, cutoff):
            if sid == "0001":
                return {"status": "EVALUATED", "core": True, "six_advantage": False}
            if sid == "0002":
                return {"status": "EVALUATED", "core": False}
            if sid == "0003":
                return {"status": "UNKNOWN"}
            raise RuntimeError("simulated data failure")

        active = classify_active_runners(runners, "2026-12-01", evaluate)
        self.assertEqual([row["bucket"] for row in active], ["core", "general", "unknown", "unknown"])
        self.assertEqual(active[0]["source"], "VCP")
        self.assertEqual(active[0]["stock_id"], "0001")

    def test_empty_active_list_is_explicit_zero_and_footer_is_present(self):
        flex = build_report_flex("2026-12-01", "10:30:00", 10, [], 0)
        encoded = json.dumps(flex, ensure_ascii=False)
        self.assertIn("🔍 B 趨勢辨識報告", encoded)
        self.assertIn("目前正在辨識：0檔", encoded)
        self.assertIn("💎 四項優勢｜0檔", encoded)
        self.assertIn("尚未確認趨勢，非正式買進訊號", encoded)
        self.assertEqual(flex["contents"]["body"]["contents"][-1]["text"], "四項優勢為盤中估算")

    def test_report_only_evaluates_when_milestone_is_due(self):
        with tempfile.TemporaryDirectory() as root:
            now = self.now
            for n in range(9):
                record_acceptance(root, "2026-12-01", str(n + 1), "N", "FLOW", now=now)
            calls = []
            result = dispatch_due_reports(root, "2026-12-01", now=now, runners=[],
                                          formal_signal_count=0,
                                          quality_evaluator=lambda *args: calls.append(args),
                                          line_enabled=True, sender=lambda *args: 200)
            self.assertEqual(result, [])
            self.assertEqual(calls, [])

    def test_failed_report_is_recorded_and_does_not_retry_or_raise(self):
        with tempfile.TemporaryDirectory() as root:
            now = self.now
            for n in range(10):
                record_acceptance(root, "2026-12-01", str(n + 1), "N", "FLOW", now=now)
            attempts = []

            def fail_sender(flex, retry_key):
                attempts.append(retry_key)
                raise TimeoutError("mock timeout")

            first = dispatch_due_reports(root, "2026-12-01", now=now, runners=[],
                                          formal_signal_count=0, quality_evaluator=lambda *args: {},
                                          line_enabled=True, sender=fail_sender)
            second = dispatch_due_reports(root, "2026-12-01", now=now, runners=[],
                                           formal_signal_count=0, quality_evaluator=lambda *args: {},
                                           line_enabled=True, sender=fail_sender)
            state = json.loads(_day_state_path(root, "2026-12-01").read_text(encoding="utf-8"))
            self.assertEqual(first[0]["status"], "UNKNOWN")
            self.assertEqual(second, [])
            self.assertEqual(len(attempts), 1)
            self.assertEqual(state["milestones"]["10"]["status"], "UNKNOWN")

    def test_successful_report_is_durably_sent_once(self):
        with tempfile.TemporaryDirectory() as root:
            now = self.now
            for n in range(10):
                record_acceptance(root, "2026-12-01", str(n + 1), "N", "FLOW", now=now)
            sends = []
            result = dispatch_due_reports(root, "2026-12-01", now=now, runners=[],
                                          formal_signal_count=0, quality_evaluator=lambda *args: {},
                                          line_enabled=True,
                                          sender=lambda flex, retry: sends.append((flex, retry)) or 200)
            second = dispatch_due_reports(root, "2026-12-01", now=now, runners=[],
                                           formal_signal_count=0, quality_evaluator=lambda *args: {},
                                           line_enabled=True,
                                           sender=lambda *args: self.fail("must not resend"))
            state = json.loads(_day_state_path(root, "2026-12-01").read_text(encoding="utf-8"))
            self.assertEqual(result[0]["status"], "SENT")
            self.assertEqual(second, [])
            self.assertEqual(len(sends), 1)
            self.assertEqual(state["milestones"]["10"]["status"], "SENT")

    def test_flex_has_requested_sections_and_entry_source(self):
        active = [{"stock_id": "2330", "name": "台積電", "source": "SURGE", "bucket": "core"}]
        flex = build_report_flex("2026-12-01", "10:30:00", 10, active, 2)
        encoded = json.dumps(flex, ensure_ascii=False)
        for expected in ("累計接收股票：10檔", "已發送正式訊號：2檔",
                         "2330 台積電｜SURGE", "一般辨識中｜0檔", "資料不足／待確認｜0檔"):
            self.assertIn(expected, encoded)

    def test_large_stock_list_stays_within_flex_component_and_text_limits(self):
        active = [{"stock_id": str(1000 + i), "name": f"測試名稱{i}",
                   "source": ("FLOW", "SURGE", "VCP")[i % 3],
                   "bucket": ("core", "general", "unknown")[i % 3]}
                  for i in range(1200)]
        flex = build_report_flex("2026-12-01", "10:30:00", 1200, active, 3)
        contents = flex["contents"]["body"]["contents"]
        text_nodes = [node["text"] for node in contents if node.get("type") == "text"]
        self.assertLessEqual(len(contents), 50)
        self.assertTrue(all(len(text) <= 2000 for text in text_nodes))
        joined = "\n".join(text_nodes)
        self.assertIn("1000 測試名稱0｜FLOW", joined)
        self.assertIn("2199 測試名稱1199｜VCP", joined)

    def test_stock_list_over_flex_component_limit_fails_closed(self):
        active = [{"stock_id": str(10000 + i), "name": f"壓力測試{i}",
                   "source": "FLOW", "bucket": "core"} for i in range(5000)]
        with self.assertRaisesRegex(ValueError, "component limit"):
            build_report_flex("2026-12-01", "10:30:00", 5000, active, 0)


if __name__ == "__main__":
    unittest.main()

