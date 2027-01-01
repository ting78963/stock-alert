import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import forward
from decision_dispatch_v1 import Dispatch
from engine import at, digest
from gated_tick_candidate_v1 import tick_gated
from recognition_history_v1 import HistoryReader
from test_four import fixture


class TickTests(unittest.TestCase):
    def test_tick_restart_risk_and_execution_without_network(self):
        days, bars, signals, proofs, briefs = fixture()
        day = days[0]
        brief = briefs[day]
        brief["payload"]["trend"]["waterline"]["target"] = 100
        brief["sha256"] = digest(brief["payload"])
        now = [at(day, "09:00:05")]
        calls = []
        def model(context, category, usage, **kwargs):
            calls.append(context["account"])
            return dict(id="synthetic-" + context["account"], result=dict(
                decision="BUY", reason="fixture", evidence=[], uncertainties=[]))
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); ledger = root / "ledger.db"; surface = root / "surface.db"
            inputs = root / "inputs"; inputs.mkdir()
            c = sqlite3.connect(surface)
            c.execute("""CREATE TABLE events(event_id TEXT,source TEXT,kind TEXT,trade_day TEXT,
              symbol TEXT,signal_at TEXT,published_at TEXT,received_at TEXT,context_json TEXT)""")
            c.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)", (
                "1", "B", "signal", day, "1000", at(day, "09:00:00"), at(day, "09:00:00"),
                at(day, "09:00:01"), json.dumps(dict(signal_class='B', recognition_price=101.2, recognition_gain_pct=1.2))))
            c.commit(); c.close()
            (inputs / "bars.json").write_text(json.dumps(bars), encoding="utf8")
            (inputs / "briefs.json").write_text(json.dumps(briefs), encoding="utf8")
            q = dict(proofs[0], signal_id="signal:1", sequence_complete=True,
                     market_at=at(day, "09:01:30"), available_at=at(day, "09:02:00"))
            (inputs / "proofs.json").write_text(json.dumps([q]), encoding="utf8")
            cal = dict(days=days, complete=True, source_ref="fixture",
                       source_sha256="fixture", available_at=at(day, "08:00:00"))
            with patch.object(forward, "now_stamp", return_value=at(day, "08:30:00")), \
                 patch.object(forward, "verify", return_value="fixture"):
                forward.init(ledger, cal, "fixture")
            clock = lambda: now[0]
            deadline = lambda account, signal, t: at(day, "09:01:00")
            for t in ("08:59:00", "09:00:05", "09:00:05", "09:02:00", "09:02:00"):
                now[0] = at(day, t)
                dispatch = Dispatch(root / "dispatch.db", clock)
                try:
                    tick_gated(ledger, surface, inputs, dispatch, deadline, "unused", 20000,
                               model, clock(), history_provider=HistoryReader(surface, root / 'empty', days))
                finally: dispatch.close()
            d = sqlite3.connect(root / "dispatch.db")
            try:
                self.assertEqual(d.execute("SELECT COUNT(*) FROM attempts WHERE stage='HISTORY'").fetchone()[0], 2)
                self.assertEqual(d.execute("SELECT COUNT(*) FROM attempts WHERE stage='HISTORY_DECISION'").fetchone()[0], 2)
            finally: d.close()
            self.assertEqual(calls.count("A2"), 1)
            self.assertLessEqual(calls.count("B2"), 1)
            c = sqlite3.connect(ledger)
            try:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM paper_results WHERE account='A2' "
                                           "AND status='SIMULATED_FILL'").fetchone()[0], 1)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM paper_decisions WHERE account='A2' "
                                           "AND id='A2:signal:1'").fetchone()[0], 1)
            finally: c.close()


if __name__ == "__main__": unittest.main()
