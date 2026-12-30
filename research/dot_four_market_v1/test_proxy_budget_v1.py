"""Offline tests for the explicitly labelled integer-share price proxy."""
import tempfile
import unittest
from pathlib import Path

from ai_research_runner_v1 import Usage, buffered_reservation
from engine import at, affordable, fee
from execution_evidence_v1 import execution_evidence, PROXY_MODEL
from policy_close_v2 import CloseMarket

DAY = "2026-12-30"
DECISION = at(DAY, "09:01:00")
MARKET = at(DAY, "09:01:01")
KNOWN = at(DAY, "09:01:02")


def proof(action="BUY"):
    return dict(proxy_model=PROXY_MODEL, source_ref="fixture", source_record_id="1",
                price_evidence_ref="fixture-price", status_evidence_ref="fixture-status",
                sequence_evidence_ref="fixture-sequence", sequence_complete=True,
                regular_market=True, limit_locked=False, halted=False, phase="D0",
                action=action, signal_id="s", symbol="2330", day=DAY, price=101.2,
                market_at=MARKET, available_at=KNOWN)


class ProxyBudgetTests(unittest.TestCase):
    def test_proxy_causality_and_status(self):
        p = execution_evidence(proof(), KNOWN, KNOWN)
        self.assertEqual(p["lot_type"], "PROXY_INTEGER")
        self.assertNotIn("executable_shares", p)
        for field, value in (("halted", True), ("limit_locked", None),
                             ("regular_market", False), ("sequence_complete", False),
                             ("available_at", at(DAY, "09:02:00"))):
            with self.assertRaises(ValueError):
                execution_evidence(dict(proof(), **{field: value}), KNOWN, KNOWN)

    def test_equal_integer_sizing_costs_and_restart_dedup(self):
        with tempfile.TemporaryDirectory() as d:
            m = CloseMarket(Path(d) / "test.sqlite", [DAY])
            try:
                for account in ("A2", "B2"):
                    ident = account + ":test"
                    m.record(account, ident, DECISION, "2330", "BUY", 0, "fixture", {})
                    m.pending[account]["2330"] = dict(id=ident, action="BUY", budget=5_000_000,
                        day=DAY, decision_at=DECISION, reason="fixture")
                    p = execution_evidence(proof(), KNOWN, KNOWN)
                    self.assertEqual(m.execute(account, "2330", KNOWN, p), "SIMULATED_FILL")
                    self.assertEqual(m.execute(account, "2330", KNOWN, p), "NO_PENDING")
                    qty = affordable(5_000_000, 10120)
                    self.assertEqual(m.state(account)["positions"]["2330"], qty)
                    self.assertLessEqual(qty * 10120 + fee(qty * 10120, "BUY"), 5_000_000)
                self.assertEqual(m.state("A2")["cash_cents"], m.state("B2")["cash_cents"])
            finally:
                m.close()

    def test_price_must_follow_decision(self):
        with tempfile.TemporaryDirectory() as d:
            m = CloseMarket(Path(d) / "test.sqlite", [DAY])
            try:
                m.record("A2", "x", MARKET, "2330", "BUY", 0, "fixture", {})
                m.pending["A2"]["2330"] = dict(id="x", action="BUY", budget=5_000_000,
                    day=DAY, decision_at=MARKET, reason="fixture")
                self.assertNotEqual(m.execute("A2", "2330", KNOWN, execution_evidence(proof(), KNOWN, KNOWN)),
                                    "SIMULATED_FILL")
            finally:
                m.close()

    def test_shared_budget_settlement_and_reconciliation(self):
        with tempfile.TemporaryDirectory() as d:
            u = Usage(Path(d) / "usage.sqlite")
            try:
                u.reserve("a", "intraday", buffered_reservation(10000))
                u.settle("a", 12018, {"usage_ref": "fixture"})
                u.reserve("b", "reflection", 1000)
                self.assertEqual(u.weekly_total("b"), 13018)
                with self.assertRaises(ValueError): u.reconcile("b", 0, "")
                u.reconcile("b", 0, "fixture: proven not launched")
                self.assertEqual(u.weekly_total("b"), 12018)
                u.reserve("c", "intraday", 330000)
                with self.assertRaises(ValueError): u.reserve("d", "history", 1000)
                u.reserve("e", "intraday", 100000)
                with self.assertRaises(ValueError): u.reserve("f", "reflection", 10000)
            finally:
                u.close()
