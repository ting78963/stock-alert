import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from research import monthly_maintenance_report_v1 as maintenance


TPE = ZoneInfo("Asia/Taipei")
DAY = "2026-12-08"
NOW = datetime(2026, 12, 8, 21, 5, tzinfo=TPE)


class ArtifactTransportError(RuntimeError):
    pass


class ChipSyncError(RuntimeError):
    pass


class MonthlyMaintenanceRetryReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "maintenance.json"
        self.now = 1000
        self.cards = []

    def tearDown(self):
        self.tmp.cleanup()

    def tick(self, chip, revenue, *, last_valid_reader=None):
        return maintenance.daily_tick(
            NOW, state_path=self.state_path, is_trading_day=lambda _day: True,
            chip_update=chip, revenue_update=revenue,
            sender=lambda card: self.cards.append(card) or True,
            clock=lambda: self.now, last_valid_reader=last_valid_reader,
            target_count=1447,
        )

    def advance_retry(self):
        self.now += maintenance.RETRY_SECONDS

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def test_first_success_and_mega_size(self):
        result = self.tick(lambda: {"trade_date": DAY, "f10_coverage": {"symbols": 1447, "complete": 1447}},
                           lambda: {"data_updated_date": DAY, "symbols": 1447, "updated": 1447})
        self.assertEqual(result, "reported")
        self.assertEqual(self.cards[0]["contents"]["size"], "mega")
        self.assertEqual(self.state()["modules"]["chip"]["status"], "done")
        self.assertEqual(self.state()["modules"]["revenue"]["status"], "done")

    def test_maintenance_flex_uses_mega_bubble(self):
        card = maintenance.build_flex(DAY, "休市・無須更新", None, "已更新", None)
        self.assertEqual(card["contents"]["size"], "mega")

    def test_first_failure_then_retry_success_clears_old_error(self):
        self.assertEqual(self.tick(lambda: {"trade_date": DAY},
                                   lambda: (_ for _ in ()).throw(ArtifactTransportError("private detail"))), "module_retry")
        before = self.state()["modules"]["revenue"]
        self.assertEqual(before["last_error"], "artifact_download_failed")
        self.assertFalse(before.get("old_data_retained", False))
        self.advance_retry()
        self.assertEqual(self.tick(lambda: {"trade_date": DAY},
                                   lambda: {"data_updated_date": DAY, "symbols": 1, "updated": 1}), "reported")
        revenue = self.state()["modules"]["revenue"]
        self.assertEqual(revenue["status"], "done")
        self.assertNotIn("last_error", revenue)
        self.assertFalse(revenue["old_data_retained"])
        card_json = json.dumps(self.cards[-1], ensure_ascii=False)
        self.assertNotIn("artifact_invalid", card_json)
        self.assertNotIn("保留舊資料：是", card_json)

    def test_multiple_failures_then_success_clears_stale_diagnostics(self):
        fail = lambda: (_ for _ in ()).throw(ChipSyncError("private detail"))
        self.assertEqual(self.tick(lambda: {"trade_date": DAY}, fail,
                                   last_valid_reader=lambda _module: DAY), "module_retry")
        for _ in range(2):
            self.advance_retry()
            self.assertEqual(self.tick(lambda: {"trade_date": DAY}, fail,
                                       last_valid_reader=lambda _module: DAY), "module_retry")
        self.assertEqual(self.state()["modules"]["revenue"]["last_error"], "artifact_integrity_failed")
        self.advance_retry()
        self.assertEqual(self.tick(lambda: {"trade_date": DAY},
                                   lambda: {"data_updated_date": DAY, "symbols": 3, "updated": 3},
                                   last_valid_reader=lambda _module: DAY), "reported")
        revenue = self.state()["modules"]["revenue"]
        self.assertEqual(revenue["status"], "done")
        self.assertNotIn("last_error", revenue)
        self.assertFalse(revenue["old_data_retained"])

    def test_final_update_failure_keeps_error_and_last_valid_date(self):
        calls = {"revenue": 0}
        def revenue():
            calls["revenue"] += 1
            raise ArtifactTransportError("private detail")
        result = self.tick(lambda: {"trade_date": DAY}, revenue,
                           last_valid_reader=lambda module: "2026-12-04" if module == "revenue" else None)
        for _ in range(maintenance.MAX_ATTEMPTS - 1):
            self.advance_retry()
            result = self.tick(lambda: {"trade_date": DAY}, revenue,
                               last_valid_reader=lambda module: "2026-12-04" if module == "revenue" else None)
        self.assertEqual(result, "failure_reported")
        revenue_state = self.state()["modules"]["revenue"]
        self.assertEqual(revenue_state["status"], "pending")
        self.assertEqual(revenue_state["last_error"], "artifact_download_failed")
        self.assertEqual(revenue_state["last_valid_date"], "2026-12-04")
        self.assertTrue(revenue_state["old_data_retained"])
        self.assertIn("上次有效資料：2026-12-04", json.dumps(self.cards[-1], ensure_ascii=False))
        self.assertEqual(revenue_state["status"], "pending")
        self.assertEqual(revenue_state["attempts"], 0)
        self.assertEqual(revenue_state["failure_rounds"], 1)

        # Failure notice does not finalize the day. A later successful sync is
        # reported once as completion without retrying the already done module.
        self.now += maintenance.EXHAUSTED_COOLDOWN_SECONDS
        self.assertEqual(
            self.tick(lambda: self.fail_unexpected(), lambda: {
                "data_updated_date": DAY, "symbols": 1, "updated": 1}),
            "reported",
        )
        final = self.state()
        self.assertEqual(final["modules"]["revenue"]["status"], "done")
        self.assertEqual(final["failure_report_status"], "sent")
        self.assertEqual(final["completion_report_status"], "sent")
        self.assertEqual(len(self.cards), 2)

        # Exercise the actual HTTP adapter with a fake LINE endpoint that
        # rejects reused retry keys, without making any network requests.
        from research.snowyowl_chip_daily_v1 import send_flex
        from urllib.error import HTTPError
        keys = set()
        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
        def fake_line(request, timeout):
            key = request.get_header("X-line-retry-key")
            self.assertTrue(key)
            if key in keys:
                raise HTTPError(request.full_url, 409, "duplicate", {}, None)
            keys.add(key)
            return Response()
        env = {"LINE_TOKEN": "offline-test", "LINE_TO_ID": "offline-test"}
        for card in self.cards:
            send_flex(card, environ=env, sender=fake_line)
        self.assertEqual(len(keys), 2)
        self.assertTrue(self.cards[0]["altText"].endswith("失敗"))
        self.assertTrue(self.cards[1]["altText"].endswith("完成"))
        with self.assertRaisesRegex(Exception, "line_transport_failure"):
            send_flex(self.cards[1], environ=env, sender=fake_line)
        self.assertEqual(len(keys), 2)

    @staticmethod
    def fail_unexpected():
        raise AssertionError("completed chip module must not be called again")

    def test_chip_success_revenue_failure_is_isolated(self):
        result = self.tick(lambda: {"trade_date": DAY},
                           lambda: (_ for _ in ()).throw(RuntimeError("network")))
        self.assertEqual(result, "module_retry")
        state = self.state()["modules"]
        self.assertEqual(state["chip"]["status"], "done")
        self.assertEqual(state["revenue"]["status"], "pending")

    def test_revenue_success_chip_failure_is_isolated(self):
        result = self.tick(lambda: (_ for _ in ()).throw(RuntimeError("calendar")),
                           lambda: {"data_updated_date": DAY, "symbols": 1, "updated": 1})
        self.assertEqual(result, "module_retry")
        state = self.state()["modules"]
        self.assertEqual(state["chip"]["status"], "pending")
        self.assertEqual(state["revenue"]["status"], "done")

    def test_partial_symbol_missing_values_are_not_module_failure(self):
        card = maintenance.build_flex(
            DAY, "已更新・部分缺值",
            {"trade_date": DAY, "f10_coverage": {"symbols": 1447, "complete": 1435}},
            "已更新・部分缺值",
            {"data_updated_date": DAY, "symbols": 1447, "updated": 1444,
             "period_counts": {"2026-10": 1444}},
            target_count=1447,
        )
        rendered = json.dumps(card, ensure_ascii=False)
        self.assertEqual(card["contents"]["size"], "mega")
        self.assertIn("已更新", rendered)
        self.assertIn("12", rendered)
        self.assertNotIn("異常：", rendered)
        self.assertIn("部分股票缺值", rendered)

    def test_legacy_failed_day_state_is_migrated_to_resumable_pending(self):
        legacy = {
            "day": DAY,
            "modules": {
                "chip": {"status": "done", "attempts": 1},
                "revenue": {"status": "failed", "attempts": maintenance.MAX_ATTEMPTS,
                            "last_error": "artifact_invalid"},
            },
            "report_status": "sent", "calendar_attempts": 0,
            "calendar_status": "open", "next_attempt_at": 0,
        }
        self.state_path.write_text(json.dumps(legacy), encoding="utf-8")
        migrated = maintenance._load(self.state_path, DAY)
        self.assertEqual(migrated["modules"]["revenue"]["status"], "pending")
        self.assertEqual(migrated["modules"]["revenue"]["attempts"], 0)
        self.assertEqual(migrated["modules"]["revenue"]["failure_rounds"], 1)
        self.assertEqual(migrated["failure_report_status"], "sent")
        self.assertEqual(migrated["completion_report_status"], "pending")

    def test_legacy_ambiguous_completion_report_is_not_resent(self):
        legacy = {
            "day": DAY,
            "modules": {
                "chip": {"status": "done", "attempts": 1},
                "revenue": {"status": "done", "attempts": 1},
            },
            "report_status": "failed", "calendar_attempts": 0,
            "calendar_status": "open", "next_attempt_at": 0,
        }
        self.state_path.write_text(json.dumps(legacy), encoding="utf-8")
        migrated = maintenance._load(self.state_path, DAY)
        self.assertEqual(migrated["completion_report_status"], "failed")


FRI="2027-04-09"
SAT="2027-04-10"
TZ=ZoneInfo("Asia/Taipei")


class ClosedDayDisplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state.json"
        self.cards = []
        self.chip_summary = {"trade_date": FRI, "f10_coverage": {"symbols": 1000, "complete": 978}}
        self.calls = []
        self.chip_reads = []

    def tick(self, *, open_day=False, prior_read_error=False, revenue_fail=False, new_periods=0, hour=21):
        now = datetime.fromisoformat((FRI if open_day else SAT)+f"T{hour:02d}:00").replace(tzinfo=TZ)
        def chip():
            self.calls.append("chip")
            if not open_day: self.fail("closed day must not update chips")
            return self.chip_summary
        def rev():
            self.calls.append("revenue")
            if revenue_fail: raise TimeoutError()
            return {"symbols":1000, "updated":997, "new_period_count":new_periods,
                    "data_updated_date":now.date().isoformat()}
        def read(day):
            self.chip_reads.append(day)
            if prior_read_error: raise sqlite3.OperationalError("fixture")
            return self.chip_summary
        return maintenance.daily_tick(now, state_path=self.state, is_trading_day=lambda _:open_day,
            chip_update=chip, revenue_update=rev, sender=lambda card:self.cards.append(card),
            target_count=1000, prior_chip_reader=read, clock=lambda:1000)

    def test_reports_closed_day_even_without_any_new_revenue_and_dedupes(self):
        self.assertEqual(self.tick(), "reported")
        rendered=json.dumps(self.cards[0], ensure_ascii=False)
        for token in [FRI,"97.80%","1,000","978","22","休市・無須更新"]:
            self.assertIn(token,rendered)
        self.assertEqual(self.calls, ["revenue"])
        self.assertEqual(self.tick(), "report_already_attempted")
        self.assertEqual(self.chip_reads,[SAT])
        self.assertEqual(len(self.cards),1)

    def test_closed_day_with_new_month_keeps_normal_sending(self):
        self.assertEqual(self.tick(new_periods=2), "reported")
        rendered=json.dumps(self.cards[0],ensure_ascii=False)
        self.assertIn("2 檔",rendered)
        self.assertIn(FRI,rendered)

    def test_closed_day_unreadable_database_does_not_fabricate_zero_or_block(self):
        self.assertEqual(self.tick(prior_read_error=True), "reported")
        rendered=json.dumps(self.cards[0],ensure_ascii=False)
        self.assertIn("未能確認",rendered)
        self.assertNotIn("0.00%",rendered)

    def test_open_day_never_reads_previous_snapshot(self):
        self.assertEqual(self.tick(open_day=True), "reported")
        self.assertEqual(self.calls,["chip","revenue"])
        self.assertEqual(self.chip_reads,[])
        self.assertIn("97.80%",json.dumps(self.cards[0],ensure_ascii=False))

    def test_no_sends_or_updates_before_preserved_time(self):
        self.assertEqual(self.tick(hour=20), "not_due")
        self.assertEqual(self.calls+self.cards+self.chip_reads,[])

    def test_closed_day_failure_notification_preserved(self):
        state=maintenance._initial(SAT)
        state["modules"]["revenue"]["attempts"]=maintenance.MAX_ATTEMPTS-1
        self.state.write_text(json.dumps(state))
        self.assertEqual(self.tick(revenue_fail=True), "failure_reported")
        self.assertIn("失敗",self.cards[0]["altText"])
        self.assertIn("97.80%",json.dumps(self.cards[0],ensure_ascii=False))

    def test_prior_summary_uses_current_universe_and_only_last_prior_day(self):
        f10=self.root/"f10.db"
        db=self.root/"stock.db"
        with sqlite3.connect(f10) as c:
            c.executescript("CREATE TABLE member(symbol TEXT); INSERT INTO member VALUES ('1101'),('1102'),('1103')")
        with sqlite3.connect(db) as c:
            c.execute("CREATE TABLE chip_concentration_latest(stock_id,trade_date,concentration_1d,concentration_3d,concentration_5d)")
            c.executemany("INSERT INTO chip_concentration_latest VALUES (?,?,?,?,?)",[
                ("1101",FRI,1,2,3), ("1102",FRI,1,None,3), ("1103","2027-04-08",1,2,3),
                ("2330",FRI,1,2,3), ("1101",SAT,1,2,3),
            ])
        self.assertEqual(maintenance._prior_chip_summary(db, f10, SAT), {
            "trade_date":FRI,"f10_coverage":{"symbols":3,"complete":1}})


if __name__ == "__main__":
    unittest.main()
