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
    _stock_row,
    build_report_flex,
    classify_active_runners,
    dispatch_due_reports,
    is_normal_trading_time,
    record_acceptance,
)
import production_worker_v2_shared_ws as worker

TPE = ZoneInfo("Asia/Taipei")


def report_inner(bubble):
    """The full-width header is followed by the padded report content box."""
    body = bubble["body"]
    return body["contents"][1]["contents"]


def core_stock_rows(core_section):
    rows = []
    for node in core_section.get("contents", []):
        if node.get("type") != "box" or node.get("layout") != "horizontal":
            continue
        first_text = node.get("contents", [{}])[0].get("contents", [{}])[0].get("text")
        if first_text != "時間":
            rows.append(node)
    return rows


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
        received = datetime(2026, 12, 1, 10, 0, 1, tzinfo=TPE)
        with mock.patch.object(worker, "now_tpe", return_value=received), \
             mock.patch.object(worker, "launch_b", return_value={
                 "ok": True, "launched": True, "key": "2026-12-01|2330"}) as launch, \
             mock.patch.object(worker, "_dispatch_b_trend_report",
                                        side_effect=lambda day: order.append("report")):
            handler.do_POST()
        self.assertEqual(order, ["response", "flush", "report"])
        self.assertEqual(launch.call_args.kwargs["received_at"], received)

    def test_legacy_discovered_at_is_not_used_as_b_received_time(self):
        with tempfile.TemporaryDirectory() as root:
            day = Path(root) / "b_live_runner_v2_p1" / "2026-12-01" / "2330"
            day.mkdir(parents=True)
            (day / "signal_event.json").write_text(json.dumps({
                "date": "2026-12-01", "stock_id": "2330", "name": "台積電",
                "recognition_source": "FLOW", "discovered_at": "09:01:00",
            }), encoding="utf-8")
            with mock.patch.object(worker, "STATE_ROOT", Path(root)):
                record = worker._trend_report_seed_records("2026-12-01")[0]
            self.assertIsNone(record["accepted_at"])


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

        accepted = {
            "0001": {"name": "優先名稱", "source": "SURGE",
                     "accepted_at": "2026-12-01T10:03:27+08:00"},
            "0002": {"accepted_at": "2026-12-01T02:04:00+00:00"},
        }
        active = classify_active_runners(runners, "2026-12-01", evaluate, accepted)
        self.assertEqual([row["bucket"] for row in active], ["core", "general", "unknown", "unknown"])
        self.assertEqual(active[0]["source"], "SURGE")
        self.assertEqual(active[0]["name"], "優先名稱")
        self.assertEqual(active[0]["stock_id"], "0001")
        self.assertEqual(active[0]["accepted_at"], "2026-12-01T10:03:27+08:00")

    def test_empty_active_list_is_explicit_zero_and_footer_is_present(self):
        flex = build_report_flex("2026-12-01", "10:30:00", 10, [], 0)
        encoded = json.dumps(flex, ensure_ascii=False)
        self.assertIn("◉ B TREND MONITOR", encoded)
        self.assertIn("趨勢辨識報告", encoded)
        self.assertIn("辨識中", encoded)
        self.assertIn("目前無符合四項優勢股票", encoded)
        self.assertIn("資料待確認｜0檔", encoded)
        self.assertIn("個股時間為B首次接收時間", encoded)
        self.assertIn("四項優勢及漲幅為盤中估算", encoded)
        self.assertNotIn("尚未確認趨勢，非正式買進訊號", encoded)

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
        active = [{"stock_id": "2330", "name": "台積電", "source": "SURGE",
                   "bucket": "core", "accepted_at": "2026-12-01T10:06:07+08:00",
                   "change_pct": 1.234}]
        flex = build_report_flex("2026-12-01", "10:30:00", 10, active, 2)
        encoded = json.dumps(flex, ensure_ascii=False)
        for expected in ("◉ B TREND MONITOR", "趨勢辨識報告", "2026-12-01", "10:30",
                         "累計接收", "辨識中", "已發訊號", "10", "2",
                         "時間", "股票", "漲幅", "台積電", "2330 · SURGE", "10:06", "+1.23%",
                         "一般辨識中｜0檔", "資料待確認｜0檔",
                         "個股時間為B首次接收時間", "四項優勢及漲幅為盤中估算"):
            self.assertIn(expected, encoded)
        self.assertNotIn("🕒", encoded)
        header = flex["contents"]["body"]["contents"][0]
        self.assertEqual(header["backgroundColor"], "#243D56")
        self.assertEqual(header["contents"][2]["contents"][1]["size"], "xxl")
        self.assertEqual(flex["contents"]["body"]["backgroundColor"], "#FFFFFF")
        self.assertEqual(flex["contents"]["body"]["paddingAll"], "none")
        inner = report_inner(flex["contents"])
        core = inner[2]
        self.assertEqual([x["contents"][0]["text"] for x in core["contents"][1]["contents"]],
                         ["時間", "股票", "漲幅"])
        row = core["contents"][2]
        time_col, stock_col, percent_col = row["contents"]
        received = time_col["contents"][0]
        self.assertEqual((received["text"], received["size"], received["weight"],
                          received["color"], received["wrap"], time_col["width"]),
                         ("10:06", "md", "bold", "#243D56", False, "64px"))
        self.assertEqual(stock_col["contents"][0]["text"], "台積電")
        self.assertEqual((stock_col["contents"][0]["size"], stock_col["contents"][0]["color"],
                          stock_col["contents"][0]["weight"]), ("md", "#222222", "bold"))
        source = stock_col["contents"][1]
        self.assertEqual((source["text"], source["size"], source["color"],
                          source["weight"], source["wrap"]),
                         ("2330 · SURGE", "sm", "#626873", "bold", False))
        self.assertEqual((percent_col["width"], percent_col["alignItems"],
                          percent_col["contents"][0]["size"], percent_col["contents"][0]["align"]),
                         ("72px", "flex-end", "md", "end"))
        two_rows = build_report_flex("2026-12-01", "10:30:00", 10,
                                     active + [{"stock_id": "2317", "name": "鴻海",
                                                "source": "FLOW", "bucket": "core",
                                                "accepted_at": "2026-12-01T10:07:00+08:00"}], 2)
        two_core = next(node for node in report_inner(two_rows["contents"])
                        if node.get("type") == "box"
                        and node.get("contents", [{}])[0].get("text", "").startswith("💎"))
        self.assertEqual(two_core["contents"][3], {"type": "separator", "color": "#D0D5DD",
                                                   "margin": "sm"})
        formal_number = inner[0]["contents"][2]["contents"][1]
        self.assertEqual(formal_number["color"], "#E53935")
        self.assertNotIn("尚未確認趨勢，非正式買進訊號", encoded)

    def test_large_list_at_flex_box_limit_and_long_name_wrap(self):
        active = [{"stock_id": str(1000 + i), "name": f"測試名稱{i}",
                   "source": "FLOW", "bucket": "core",
                   "accepted_at": None, "change_pct": None}
                  for i in range(49)]
        paged = build_report_flex("2026-12-01", "10:30:00", 49, active, 3)
        self.assertEqual(paged["contents"]["type"], "carousel")
        self.assertGreater(len(paged["contents"]["contents"]), 1)
        for bubble in paged["contents"]["contents"]:
            encoded_bubble = json.dumps(bubble, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.assertLessEqual(len(encoded_bubble), 30000)

        long_name = [{"stock_id": "2330", "name": "超長名稱" + "股" * 400,
                      "source": "FLOW", "bucket": "core",
                      "accepted_at": None, "change_pct": None}]
        long_flex = build_report_flex("2026-12-01", "10:30:00", 1, long_name, 0)
        core_section = next(node for node in report_inner(long_flex["contents"])
                            if node.get("type") == "box"
                            and node.get("contents", [{}])[0].get("text", "").startswith("💎"))
        long_row = core_section["contents"][2]
        self.assertTrue(long_row["contents"][1]["contents"][0]["wrap"])

        normal = [{"stock_id": str(1000 + i), "name": f"名稱{i}",
                   "source": "FLOW", "bucket": "core",
                   "accepted_at": "2026-12-01T09:30:00+08:00", "change_pct": 1.0}
                  for i in range(30)]
        normal_flex = build_report_flex("2026-12-01", "10:30:00", 30, normal, 0)
        bubbles = (normal_flex["contents"]["contents"]
                   if normal_flex["contents"]["type"] == "carousel"
                   else [normal_flex["contents"]])
        for bubble in bubbles:
            bubble_size = len(json.dumps(bubble, ensure_ascii=False,
                                         separators=(",", ":")).encode("utf-8"))
            self.assertLessEqual(bubble_size, 30000)

    def test_stock_list_over_flex_component_limit_fails_closed(self):
        active = [{"stock_id": str(10000 + i), "name": f"壓力測試{i}",
                   "source": "FLOW", "bucket": "core"} for i in range(50)]
        flex = build_report_flex("2026-12-01", "10:30:00", 50, active, 0)
        self.assertEqual(flex["contents"]["type"], "carousel")
        stock_ids = []
        for bubble in flex["contents"]["contents"]:
            core = next(node for node in report_inner(bubble)
                        if node.get("type") == "box"
                        and node.get("contents", [{}])[0].get("text", "").startswith("💎"))
            self.assertLessEqual(len(core["contents"]), 50)
            stock_ids.extend(row["contents"][1]["contents"][1]["text"].split(" · ")[0]
                             for row in core_stock_rows(core))
        self.assertEqual(len(stock_ids), 50)

    def test_flex_bubble_byte_limit_fails_closed(self):
        active = [{"stock_id": str(1000 + i), "name": "長名稱" + "股" * 700,
                   "source": "FLOW", "bucket": "core"} for i in range(40)]
        flex = build_report_flex("2026-12-01", "10:30:00", 40, active, 0)
        self.assertEqual(flex["contents"]["type"], "carousel")
        self.assertGreater(len(flex["contents"]["contents"]), 1)

    def test_non_core_stocks_are_counts_only_and_do_not_trigger_paging(self):
        active = [{"stock_id": str(1000+i), "name": f"不列出的股票{i}",
                   "source": "FLOW", "bucket": "general"} for i in range(80)]
        active.extend({"stock_id": str(2000+i), "name": f"待確認{i}",
                       "source": "SURGE", "bucket": "unknown"} for i in range(60))
        flex = build_report_flex("2026-12-01", "10:30:00", 140, active, 0)
        self.assertEqual(flex["contents"]["type"], "bubble")
        encoded = json.dumps(flex, ensure_ascii=False)
        self.assertIn("一般辨識中｜80檔", encoded)
        self.assertIn("資料待確認｜60檔", encoded)
        self.assertNotIn("不列出的股票", encoded)
        self.assertNotIn("待確認0", encoded)

    def test_core_list_beyond_carousel_capacity_fails_closed_without_truncation(self):
        active = [{"stock_id": str(1000+i), "name": f"股{i}",
                   "source": "FLOW", "bucket": "core"} for i in range(600)]
        with self.assertRaisesRegex(ValueError, "carousel bubble limit"):
            build_report_flex("2026-12-01", "10:30:00", 600, active, 0)

    def test_change_percent_colors_and_missing_fields(self):
        expected = ((2.345, "+2.35%", "#E53935"), (-1.2, "-1.20%", "#2E9E55"),
                    (0, "0.00%", "#8A8A8A"), (None, "—", "#8A8A8A"),
                    (4.25, "+4.25%", "#E53935"), (9.99, "+9.99%", "#E53935"),
                    (10.0, "+10.00%", "#E53935"), (-10.0, "-10.00%", "#2E9E55"))
        for change, text, color in expected:
            row = _stock_row({"stock_id": "0001", "name": "測試", "source": "FLOW",
                              "accepted_at": None, "change_pct": change})
            price = row["contents"][2]["contents"][0]
            self.assertEqual((price["text"], price["color"], price["weight"]),
                             (text, color, "bold"))
            self.assertEqual((price["size"], price["wrap"], row["contents"][2]["width"],
                              row["contents"][2]["alignItems"], price["align"]),
                             ("md", False, "72px", "flex-end", "end"))

    def test_receive_time_is_not_report_time_and_change_uses_prior_close(self):
        runner = FakeRunner("2330")
        accepted = {"2330": {"name": "台積電", "source": "FLOW",
                              "accepted_at": "2026-12-01T10:02:31+08:00"}}
        active = classify_active_runners(
            [("2330", runner)], "2026-12-01",
            lambda *args: {"status": "EVALUATED", "core": True, "previous_close": 9.5},
            accepted)
        self.assertEqual(active[0]["accepted_at"], "2026-12-01T10:02:31+08:00")
        self.assertAlmostEqual(active[0]["change_pct"], (10 / 9.5 - 1) * 100)
        flex = build_report_flex("2026-12-01", "10:30", 10, active, 0)
        encoded = json.dumps(flex, ensure_ascii=False)
        self.assertIn("10:02", encoded)
        self.assertNotIn("🕒", encoded)
        core = next(node for node in report_inner(flex["contents"])
                    if node.get("type") == "box"
                    and node.get("contents", [{}])[0].get("text", "").startswith("💎"))
        self.assertEqual(core_stock_rows(core)[0]["contents"][0]["contents"][0]["text"], "10:02")

    def test_core_rows_sort_by_first_received_then_stock_id_unknown_last(self):
        active = [
            {"stock_id": "3000", "name": "後到", "source": "FLOW", "bucket": "core",
             "accepted_at": "2026-12-01T09:10:00+08:00"},
            {"stock_id": "2330", "name": "同時乙", "source": "SURGE", "bucket": "core",
             "accepted_at": "2026-12-01T09:05:00+08:00"},
            {"stock_id": "1101", "name": "同時甲", "source": "FLOW", "bucket": "core",
             "accepted_at": "2026-12-01T09:05:00+08:00"},
            {"stock_id": "0050", "name": "時間未知", "source": "SURGE", "bucket": "core",
             "accepted_at": None},
        ]
        flex = build_report_flex("2026-12-01", "10:30", 4, active, 0)
        core = next(node for node in report_inner(flex["contents"])
                    if node.get("type") == "box"
                    and node.get("contents", [{}])[0].get("text", "").startswith("💎"))
        displayed = [node["contents"][1]["contents"][1]["text"].split(" · ")[0]
                     for node in core_stock_rows(core)]
        self.assertEqual(displayed, ["1101", "2330", "3000", "0050"])


if __name__ == "__main__":
    unittest.main()
