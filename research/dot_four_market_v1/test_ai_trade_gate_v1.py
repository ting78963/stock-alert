import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from ai_trade_gate_v1 import snapshot, apply_entry
from autonomous_research_v1 import Journal, validate_proposal
from engine import digest

T = "2026-12-29T10:00:00+08:00"
LATER = "2026-12-29T10:00:01+08:00"
SIGNAL = dict(id="signal:1", day="2026-12-29", symbol="1234", received_at=T)


class Market:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE log (kind TEXT)")
        self.pending = {"A2": {}, "B2": {}}

    def state(self, a): return {"cash": 100}
    def version(self, a): return "v1"
    def plan_entry(self, a, signal, t, rows, brief):
        self.db.execute("INSERT INTO log VALUES ('BUY')")
        self.pending[a][signal["symbol"]] = {"action": "BUY"}
        return True
    def record(self, *args): self.db.execute("INSERT INTO log VALUES (?)", (args[4],))
    def journal(self, *args): pass


class GateTest(unittest.TestCase):
    def setUp(self):
        self.m = Market()
        self.ctx = snapshot(self.m, "A2", SIGNAL, [], None, T, "FORWARD")
    def tearDown(self): self.m.db.close()
    def proposal(self, action):
        return dict(context_sha256=digest(self.ctx), completed_at=LATER, run_id="run1",
                    result=dict(decision=action, reason="evidence", evidence=[], uncertainties=[]))
    def test_veto_rolls_back_tentative_order(self):
        self.assertFalse(apply_entry(self.m, self.ctx, self.proposal("SKIP"), SIGNAL, [], None, LATER))
        self.assertEqual(self.m.db.execute("SELECT kind FROM log").fetchall(), [("SKIP",)])
        self.assertFalse(self.m.pending["A2"])
    def test_buy_still_uses_existing_risk_engine(self):
        self.assertTrue(apply_entry(self.m, self.ctx, self.proposal("BUY"), SIGNAL, [], None, LATER))
        self.assertIn("1234", self.m.pending["A2"])
    def test_future_proposal_rejected(self):
        with self.assertRaises(ValueError):
            validate_proposal(self.ctx, self.proposal("BUY"), T, ("BUY", "SKIP"))
    def test_changed_state_rejected(self):
        self.m.pending["A2"]["9999"] = {"action": "BUY"}
        with self.assertRaises(ValueError):
            apply_entry(self.m, self.ctx, self.proposal("BUY"), SIGNAL, [], None, LATER)
    def test_future_bar_rejected(self):
        with self.assertRaises(ValueError):
            snapshot(self.m, "A2", SIGNAL, [dict(day="2026-12-28", source_ref="x",
                     available_at="2026-12-30T00:00:00+08:00")], None, T, "FORWARD")
    def test_reflection_cannot_trade(self):
        ctx = dict(self.ctx, task="RETROSPECTIVE_REFLECTION")
        with self.assertRaises(ValueError):
            validate_proposal(ctx, dict(self.proposal("BUY"), context_sha256=digest(ctx)),
                              LATER, ("BUY",))
    def test_journal_append_only(self):
        with tempfile.TemporaryDirectory() as d:
            j = Journal(Path(d) / "journal.sqlite")
            try:
                j.append("id", "START", {})
                with self.assertRaises(sqlite3.IntegrityError):
                    j.db.execute("DELETE FROM records")
            finally: j.close()

    def test_existing_engine_veto_and_audit(self):
        from test_four import fixture
        from policy_close_v2 import CloseMarket
        from engine import at, known_bars, brief_view
        days, bars, signals, _, briefs = fixture()
        day = days[0]
        t = at(day, "09:00:02")
        b = brief_view(briefs[day], day, at(day, "08:59:00"))
        b["target_pct"] = 100
        m = CloseMarket(":memory:", days)
        try:
            s = signals[0]
            rows = known_bars(bars, s["symbol"], day, t)
            ctx = snapshot(m, "A2", s, rows, b, t, "FORWARD")
            p = dict(context_sha256=digest(ctx), completed_at=t, run_id="synthetic",
                     result=dict(decision="SKIP", reason="synthetic veto",
                                 evidence=[], uncertainties=[]))
            self.assertFalse(apply_entry(m, ctx, p, s, rows, b, t))
            self.assertFalse(m.pending["A2"])
            self.assertEqual(m.db.execute("SELECT action FROM paper_decisions WHERE account='A2'")
                             .fetchone()[0], "SKIP")
            self.assertEqual(m.db.execute("SELECT COUNT(*) FROM dot_journal WHERE kind='ai_entry_review'")
                             .fetchone()[0], 1)
        finally:
            m.close()


if __name__ == "__main__": unittest.main()
