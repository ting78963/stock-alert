"""Closed-day reporting policy, with no external API or LINE traffic."""
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from zoneinfo import ZoneInfo

from research import latest_market_data_v1 as revenue
from research import monthly_maintenance_report_v1 as report

FRI="2027-04-09"
SAT="2027-04-10"
TZ=ZoneInfo("Asia/Taipei")

class ClosedDayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state.json"
        self.cards = []
        self.chip_summary = {"trade_date": FRI,
                             "f10_coverage": {"symbols": 1000, "complete": 978}}
        self.calls = []

    def tick(self, count=0, *, open_day=False, prior="default", reader=None, rev_update=None):
        now = datetime.fromisoformat((FRI if open_day else SAT)+"T21:00").replace(tzinfo=TZ)
        def chip():
            if not open_day:
                self.fail("chip updater was invoked on the closed date")
            return self.chip_summary
        def rev():
            self.calls.append("revenue")
            values = {"symbols": 1000, "updated": 997, "data_updated_date": now.date().isoformat()}
            if count is not None:
                values["changed_count"] = count
            return values
        return report.daily_tick(now, state_path=self.state, is_trading_day=lambda _: open_day,
                                 chip_update=chip, revenue_update=rev_update or rev,
                                 sender=lambda card: self.cards.append(card),
                                 target_count=1000,
                                 prior_chip_reader=lambda _:self.chip_summary if prior=="default" else prior,
                                 current_data_reader=reader, clock=lambda:1000)

    def test_noop_closed_sync_runs_revenue_but_stays_silent(self):
        self.assertEqual(self.tick(), "closed_no_change")
        self.assertEqual(self.calls, ["revenue"])
        self.assertFalse(self.cards)
        self.assertEqual(json.loads(self.state.read_text())["completion_report_status"], "skipped")
        self.assertEqual(self.tick(), "report_already_attempted")
        self.assertEqual(self.calls, ["revenue"])
        self.assertFalse(self.cards)

    def test_revenue_correction_closed_shows_prior_chip_and_sends_once(self):
        self.assertEqual(self.tick(1), "reported")
        rendered = json.dumps(self.cards[0], ensure_ascii=False)
        for token in [FRI, "97.80%", "978", "休市・無須更新", "新增或修正"]:
            self.assertIn(token, rendered)
        self.assertEqual(self.tick(1), "report_already_attempted")
        self.assertEqual(len(self.cards), 1)

    def test_unknown_metrics_never_look_like_zero(self):
        self.assertEqual(self.tick(1, prior=None), "reported")
        rendered = json.dumps(self.cards[0], ensure_ascii=False)
        self.assertIn("未能確認", rendered)
        self.assertNotIn("0.00%", rendered)

    def test_legacy_or_lost_delta_does_not_suppress(self):
        self.assertEqual(self.tick(count=None), "reported")

    def test_reconcile_preserves_persisted_day_delta(self):
        state=report._initial(SAT)
        state["modules"]["revenue"].update(status="done", summary={"data_updated_date":SAT,
            "changed_count":0,"new_period_count":0})
        self.state.write_text(json.dumps(state))
        self.assertEqual(self.tick(reader=lambda n,d:{"data_updated_date":d,"updated":997,"symbols":1000}),
                         "closed_no_change")
        self.assertEqual(self.calls, [])
        self.assertFalse(self.cards)

    def test_open_day_is_unchanged(self):
        self.assertEqual(self.tick(open_day=True), "reported")
        self.assertEqual(len(self.cards), 1)

    def test_failure_alert_not_swallowed(self):
        state=report._initial(SAT)
        state["modules"]["revenue"]["attempts"]=report.MAX_ATTEMPTS-1
        self.state.write_text(json.dumps(state))
        def fail():
            raise TimeoutError()
        self.assertEqual(self.tick(rev_update=fail), "failure_reported")
        self.assertIn("失敗", self.cards[0]["altText"])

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
        self.assertEqual(report._prior_chip_summary(db, f10, SAT), {
            "trade_date":FRI,"f10_coverage":{"symbols":3,"complete":1}})

class ActualRevenueDiffTests(unittest.TestCase):
    def test_sync_diff_excludes_refresh_and_includes_same_month_correction(self):
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/"test.sqlite3"
            db.touch()
            def apply(date, values, period="2027-03"):
                symbols=sorted(values)
                rows=[]
                for k,x in values.items():
                    first=FRI if x is not None else None
                    rows.append(dict(zip(revenue.REVENUE_FIELDS, (k,period if x is not None else None,x,
                        None,None,None,None,first,revenue.acquisition_day_number(first,date),date,
                        "MOPS_T21_TEST" if x is not None else None))))
                raw=json.dumps(rows,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()
                payload={"schema":revenue.REVENUE_SCHEMA,"data_class":"PROVIDER_SNAPSHOT",
                    "data_updated_date":date,"f10_symbol_count":len(symbols),"f10_symbols_sha256":revenue._symbols_hash(symbols),
                    "rows_sha256":hashlib.sha256(raw).hexdigest(),"rows":rows}
                return revenue.sync_revenue_latest(db,payload,date,symbols)
            self.assertEqual(apply(FRI,{"1101":80,"1102":None})["changed_count"],1)
            same=apply(SAT,{"1101":80,"1102":None,"1103":None})
            self.assertEqual(same["updated"],1)
            self.assertEqual(same["rows_written"],3)
            self.assertEqual(same["changed_count"],0)
            update=apply(SAT,{"1101":81,"1102":None,"1103":15})
            self.assertEqual(update["changed_count"],2)
            self.assertEqual(update["new_period_count"],0)
            self.assertEqual(apply(SAT,{"1101":81,"1102":None,"1103":15},"2027-04")["changed_count"],2)
