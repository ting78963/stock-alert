import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import line_indicator_snapshot_v1 as snapshot
from line_indicator_flex_preview_v1 import advantage_lines
from line_strong_liquidity_v1 import publish_snapshot, assess_liquidity, TZ

DAY = "2026-12-18"
HISTORY = [{"date": d} for d in ("2026-12-11","2026-12-14","2026-12-15","2026-12-16","2026-12-17")]

class StrongLiquidityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "quotes"
        self.db = Path(self.tmp.name) / "daily.sqlite"
        with sqlite3.connect(self.db) as db:
            db.execute("CREATE TABLE daily_ohlcv(symbol TEXT, day TEXT, volume_zhang REAL)")
            db.executemany("INSERT INTO daily_ohlcv VALUES(?,?,?)",
                [("1301", r["date"], 4000) for r in HISTORY] + [("1301",DAY,1),("1301","2026-12-21",1)])
        self.time = datetime(2026,12,18,9,31,45,tzinfo=TZ)

    def publish(self, lots=6000, amount=50_000_000, when=None, day=DAY):
        publish_snapshot([{"stock_id":"1301","date":day,"total_volume":lots,"total_amount":amount}],
                         when or self.time, self.root)

    def assess(self, cutoff="09:31:59"):
        return assess_liquidity("1301",DAY,cutoff,HISTORY,self.db,self.root)

    def test_inclusive_gates_and_future_daily_rows_ignored(self):
        self.publish()
        r=self.assess()
        self.assertEqual(r["status"],"PASS")
        self.assertEqual(r["raw_volume_ratio"],1.5)
        self.assertEqual(r["amount_twd"],50_000_000)
        self.assertEqual(r["prior5_average_lots"],4000)

    def test_each_gate_separately(self):
        for lots,amount,reason in [(3999,50_000_000,"absolute_gates_unconfirmed"),
            (6000,49_999_999,"absolute_gates_unconfirmed"),(5999,50_000_000,"ratio_gate")]:
            self.publish(lots,amount)
            r=self.assess()
            self.assertNotEqual(r["status"],"PASS")
            self.assertEqual(r["reason"],reason)
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE daily_ohlcv SET volume_zhang=2000 WHERE day<?",(DAY,))
        self.publish(4000)
        self.assertEqual(self.assess()["status"],"PASS")

    def test_future_snapshot_never_used(self):
        self.publish(5999)
        self.publish(6000,when=self.time+timedelta(minutes=1))
        self.assertEqual(self.assess()["status"],"NOT_PASS")
        self.assertEqual(self.assess("09:32:59")["status"],"PASS")

    def test_stale_missing_and_wrong_day(self):
        self.assertEqual(self.assess()["status"],"UNKNOWN")
        self.publish(day="2026-12-17")
        self.assertEqual(self.assess()["status"],"UNKNOWN")
        self.publish()
        self.assertEqual(self.assess("09:33:59")["status"],"UNKNOWN")

    def test_invalid_and_duplicate_values(self):
        self.publish(float("nan"))
        self.assertEqual(self.assess()["status"],"UNKNOWN")
        row={"stock_id":"1301","date":DAY,"total_volume":6000,"total_amount":50_000_000}
        publish_snapshot([row,row],self.time,self.root)
        self.assertEqual(self.assess()["status"],"UNKNOWN")

    def test_bounded_slots(self):
        for m in range(12):
            self.publish(when=self.time+timedelta(minutes=m))
        self.assertEqual(len(list(self.root.iterdir())),3)

    def test_missing_prior5(self):
        self.publish()
        with sqlite3.connect(self.db) as db:
            db.execute("DELETE FROM daily_ohlcv WHERE day='2026-12-17'")
        self.assertEqual(self.assess()["reason"],"prior5_unavailable")

    def test_single_label_only_if_both_gates(self):
        rows=[{"date":DAY,"open":100,"high":101,"low":99,"close":100}]
        history=[dict(r,open=100,high=101,low=99,close=100) for r in HISTORY]
        for tech, status, expected in [(True,"PASS",True),(True,"NOT_PASS",False),
                (True,"UNKNOWN",False),(False,"PASS",False)]:
            with self.subTest(tech=tech,status=status), \
                 patch.object(snapshot,"completed_daily_rows",return_value=history), \
                 patch.object(snapshot,"append_partial_day",return_value=history+rows), \
                 patch.object(snapshot,"strong_buy",return_value=tech), \
                 patch.object(snapshot,"assess_liquidity",return_value={"status":status}), \
                 patch.object(snapshot,"assess_quality",return_value={}):
                result=snapshot.compute_indicators("1301",DAY,rows,"09:31:59",self.db)
                self.assertIs(result["strong_buy"],expected)
                labels=[x["text"] for x in advantage_lines(result)]
                self.assertEqual(labels,["🔥 強勢辨識訊號 🔥"] if expected else [])

    def test_liquidity_error_no_loss_of_existing_indicators(self):
        history=[dict(r,open=100,high=101,low=99,close=100) for r in HISTORY]
        rows=[dict(history[-1],date=DAY)]
        with patch.object(snapshot,"completed_daily_rows",return_value=history), \
             patch.object(snapshot,"append_partial_day",return_value=history+rows), \
             patch.object(snapshot,"strong_buy",return_value=True), \
             patch.object(snapshot,"assess_liquidity",side_effect=OSError("unavailable")), \
             patch.object(snapshot,"assess_quality",return_value={"status":"UNKNOWN"}):
            r=snapshot.compute_indicators("1301",DAY,rows,"09:31:59",self.db)
        self.assertFalse(r["strong_buy"])
        self.assertIn("osc",r)
        self.assertEqual(r["strong_liquidity"]["status"],"UNKNOWN")

if __name__ == "__main__":
    unittest.main()
