import unittest
from datetime import timedelta

from hw_decision_diagnostics_v1 import Journal, evaluate, market_context, ts
from hw_decision_diagnostics_demo_v1 import fixture


class DiagnosticTests(unittest.TestCase):
    def test_cross_day_fixture(self):
        rows = fixture()
        self.assertEqual([r["reason_code"] for r in rows],
                         ["BLOCKED_MARKET_DATA", "WAIT_PULLBACK", "BLOCKED_RISK",
                          "WAIT_RESTRENGTHEN", "BUY", "SKIP"])
        self.assertEqual(len({r["event_time"][:10] for r in rows}), 2)
        self.assertTrue(all(r["execution"] == "NONE" and r["data_basis"] == "SYNTHETIC" for r in rows))

    def test_market_future_rejected(self):
        bars = [dict(kind="DAILY", end_at=d+"T13:30:00+08:00",
                     available_at=d+"T14:00:00+08:00", complete=True, close=p)
                for d,p in (("2026-12-17", 100), ("2026-12-18", 101))]
        self.assertEqual(market_context(bars,"2026-12-18T10:00:00+08:00","fixture","ASSUMED")["status"],
                         "UNKNOWN")
        self.assertTrue(market_context(bars,"2026-12-18T15:00:00+08:00","fixture","ASSUMED")["up"])
        bars[1]["end_at"] = "2026-12-18T10:00:00+08:00"
        self.assertEqual(market_context(bars,"2026-12-18T15:00:00+08:00","fixture","ASSUMED")["status"],
                         "UNKNOWN")

    def test_incomplete_and_missing_market(self):
        self.assertEqual(market_context([],"2026-12-18T10:00:00+08:00")["status"], "UNKNOWN")
        bars = [dict(kind="MINUTE", end_at=f"2026-12-18T09:0{i}:00+08:00",
                     available_at=f"2026-12-18T09:0{i}:00+08:00", complete=False, close=100+i)
                for i in (1,2)]
        self.assertEqual(market_context(bars,"2026-12-18T10:00:00+08:00","fixture","ASSUMED")["status"],
                         "UNKNOWN")

    def args(self):
        return dict(event_time="2026-12-18T10:00:00+08:00", signal_id="fixture",
                    signal_available_at="2026-12-18T09:59:00+08:00", account_id="DOTA",
                    minute_k_cutoff="2026-12-18T09:59:00+08:00",
                    minute_available_at="2026-12-18T09:59:00+08:00",
                    data_basis="SYNTHETIC", input_source_ref="fixture",
                    history_available_at="2026-12-18T09:00:00+08:00", history=[],
                    day="2026-12-18", price=100, market=market_context([],"2026-12-18T10:00:00+08:00"))

    def test_future_signal_and_minute_rejected(self):
        a = self.args()
        with self.assertRaises(ValueError):
            evaluate(**dict(a, signal_available_at="2026-12-18T10:01:00+08:00"))
        with self.assertRaises(ValueError):
            evaluate(**dict(a, minute_available_at="2026-12-18T10:01:00+08:00"))
        with self.assertRaises(ValueError):
            evaluate(**dict(a, history=[dict(day="2026-12-18",close=100)]))

    def test_journal_idempotent_and_conflict(self):
        j = Journal(":memory:")
        try:
            row = evaluate(**self.args())
            a = j.append(row)
            self.assertEqual(a, j.append(row))
            self.assertEqual(j.db.execute("SELECT count(*) FROM diagnostics").fetchone()[0], 1)
            with self.assertRaises(ValueError):
                j.append(dict(row, reason_code="SKIP"))
        finally:
            j.close()

    def test_no_ai_or_human_claim(self):
        a = self.args()
        self.assertEqual(evaluate(**a)["decision_source"], "RULES")
        self.assertEqual(evaluate(**dict(a, account_id="DOTB"))["decision_source"], "PROXY")
        self.assertEqual(evaluate(**a)["execution"], "NONE")


if __name__ == "__main__":
    unittest.main()
