import json
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path

from ai_research_runner_v1 import Usage
from ai_trade_gate_v1 import snapshot
from decision_dispatch_v1 import Dispatch, apply_once, scheduled_entry
from engine import at, brief_view, known_bars, ts
from evidence_archive_v1 import Archive
from execution_evidence_v1 import execution_evidence
from policy_close_v2 import CloseMarket
from pull_render_snapshot_v1 import pull
from test_four import fixture
from verified_inputs_v1 import ingest, publish


class Readiness(unittest.TestCase):
    def test_source_capture_is_idempotent_and_not_backdated(self):
        with tempfile.TemporaryDirectory() as d:
            now = "2026-12-29T01:00:00+00:00"
            archive = Archive(Path(d) / "a.db", lambda: ts(now))
            rows = [dict(symbol="2330", day="2026-12-28", open=100, high=110, low=90, close=105)]
            b = [("bar", rows, "reviewed:fixture", now, "hash")]
            try:
                self.assertEqual(ingest(archive, b, now), 1)
                self.assertEqual(ingest(archive, b, now), 0)
                publish(archive, Path(d) / "out")
                row = json.loads((Path(d) / "out/bars.json").read_text())[0]
                self.assertEqual(row["available_at"], ts(now))
                self.assertEqual(row["source_time_status"], "UNKNOWN")
                with self.assertRaises(ValueError):
                    ingest(archive, b, "2026-12-28T00:00:00+00:00")
            finally: archive.close()

    def test_print_cannot_be_execution_proof(self):
        with self.assertRaises(ValueError):
            execution_evidence(dict(price=100, market_at="2026-12-29T01:00:30+00:00"),
                               "2026-12-29T01:01:00+00:00", "2026-12-29T01:01:00+00:00")

    def test_execution_requires_lot_status_and_sequence(self):
        t = "2026-12-29T01:01:00+00:00"
        p = dict(source_ref="fixture", source_record_id="1", execution_evidence_ref="e",
                 lot_evidence_ref="l", status_evidence_ref="s", sequence_evidence_ref="q",
                 sequence_complete=True, phase="D0", action="BUY", signal_id="s1",
                 symbol="2330", day="2026-12-29", lot_type="ODD", executable_shares=5,
                 limit_locked=False, halted=False, price=100,
                 market_at="2026-12-29T01:00:30+00:00", available_at=t)
        self.assertEqual(execution_evidence(p, t, t)["executable_shares"], 5)
        for field, value in (("halted", True), ("limit_locked", None),
                             ("sequence_complete", False), ("executable_shares", 0)):
            with self.assertRaises(ValueError):
                execution_evidence(dict(p, **{field: value}), t, t)

    def test_overrun_blocks_further_reservations(self):
        with tempfile.TemporaryDirectory() as d:
            u = Usage(Path(d) / "u.db")
            try:
                u.reserve("a", "intraday", 1000)
                u.settle("a", 1001, dict(over_reservation=True))
                with self.assertRaisesRegex(ValueError, "prior overrun"):
                    u.reserve("b", "intraday", 1000)
            finally: u.close()

    def test_readonly_snapshot_adapter_without_network(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "surface.db"; c = sqlite3.connect(db)
            c.execute("CREATE TABLE events(symbol,kind,source)")
            c.execute("INSERT INTO events VALUES ('2330','signal','B')"); c.commit(); c.close()
            out = Path(d) / "snapshot.json"
            def fake(cmd, **kw):
                self.assertIn("StrictHostKeyChecking=yes", cmd)
                self.assertIn("mode=ro", kw["input"].decode())
                return SimpleNamespace(returncode=0, stdout=b'{"bars":[],"index":[]}')
            self.assertEqual(pull(db, "2026-12-28", "user@host", "key", "hosts", out, fake),
                             dict(bars=0, index=0))
            with self.assertRaises(FileExistsError):
                pull(db, "2026-12-28", "user@host", "key", "hosts", out, fake)

    def test_scheduled_dispatch_restart_and_engine_fill(self):
        days, bars, signals, proofs, briefs = fixture()
        day = days[0]; times = [at(day, "09:00:02")]
        clock = lambda: times[0]
        b = brief_view(briefs[day], day, at(day, "08:59:00")); b["target_pct"] = 100
        m = CloseMarket(":memory:", days)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "dispatch.db"; calls = []
            def model(context, category, usage, **kw):
                calls.append(kw); times[0] = at(day, "09:00:03")
                return dict(id="fixture-run", result=dict(decision="BUY", reason="fixture",
                            evidence=[], uncertainties=[]))
            s = signals[0]; rows = known_bars(bars, s["symbol"], day, clock())
            deadline = at(day, "09:01:00")
            q = Dispatch(path, clock)
            try: self.assertTrue(scheduled_entry(m, q, "A2", s, rows, b, deadline,
                                                 "unused", 20000, model))
            finally: q.close()
            q = Dispatch(path, clock)
            try: self.assertEqual(scheduled_entry(m, q, "A2", s, rows, b, deadline,
                                                  "unused", 20000, model), "ALREADY_RECORDED")
            finally: q.close()
            try:
                self.assertEqual(len(calls), 1)
                proof = dict(proofs[0], source_record_id="fixture-proof",
                             execution_evidence_ref="fixture", lot_evidence_ref="fixture",
                             status_evidence_ref="fixture", sequence_evidence_ref="fixture",
                             sequence_complete=True)
                proof = execution_evidence(proof, proof["available_at"], proof["available_at"])
                self.assertEqual(m.execute("A2", s["symbol"], proof["available_at"], proof), "SIMULATED_FILL")
            finally: m.close()

    def test_late_result_is_never_accepted_or_retried(self):
        day = "2026-12-29"; times = [at(day, "09:00:01")]
        ctx = dict(task="TRADE_PROPOSAL", timeline="FORWARD", account="B2", event_id="s",
                   available_at=times[0], snapshot=dict(signal=dict(day=day)))
        def late(*args, **kw):
            times[0] = at(day, "09:01:01")
            return dict(id="late", result={})
        with tempfile.TemporaryDirectory() as d:
            q = Dispatch(Path(d) / "d.db", lambda: times[0])
            try:
                with self.assertRaisesRegex(ValueError, "late result"):
                    q.decide(ctx, at(day, "09:01:00"), "unused", 20000, late)
                times[0] = at(day, "09:00:05")
                with self.assertRaisesRegex(ValueError, "prior attempt"):
                    q.decide(ctx, at(day, "09:01:00"), "unused", 20000, late)
            finally: q.close()

    def test_risk_veto_overrides_ai_buy(self):
        days, bars, signals, _, briefs = fixture()
        day = days[0]; now = at(day, "09:00:02")
        b = brief_view(briefs[day], day, at(day, "08:59:00"))  # zero exposure
        m = CloseMarket(":memory:", days)
        with tempfile.TemporaryDirectory() as d:
            q = Dispatch(Path(d) / "dispatch.db", lambda: now)
            try:
                s = signals[0]; rows = known_bars(bars, s["symbol"], day, now)
                def buy(*args, **kwargs):
                    self.fail("risk rejection must not consume model quota")
                self.assertEqual(scheduled_entry(m, q, "B2", s, rows, b,
                                 at(day, "09:01:00"), "unused", 20000, buy), "RISK_REJECTED")
                self.assertFalse(m.pending["B2"])
                self.assertEqual(m.db.execute("SELECT action FROM paper_decisions WHERE account='B2'")
                                 .fetchone()[0], "SKIP")
            finally: q.close(); m.close()


if __name__ == "__main__": unittest.main()
