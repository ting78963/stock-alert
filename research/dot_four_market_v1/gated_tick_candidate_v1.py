"""Isolated, opt-in scheduler adapter. Not installed in the live task.

Run in a dedicated single-threaded research process. The caller supplies an
approved deadline policy, token reservation and runner. Rotation is blocked
until its separate approval/exit contract is implemented.
"""
from threading import Lock

import two_account_forward_v1 as two
from decision_dispatch_v1 import scheduled_entry
from engine import ts

_LOCK = Lock()


class EntryView:
    """Use the original risk engine without recursing into the AI adapter."""
    def __init__(self, market, base):
        self.market, self.base = market, base

    def __getattr__(self, name):
        return getattr(self.market, name)

    def plan_entry(self, *args):
        return self.base.plan_entry(self.market, *args)


def tick_gated(ledger, surface, inputs, dispatch, deadline_for, usage_path,
               reserve_tokens, runner, clock=None, history_provider=None, outcome_provider=None, industry_provider=None):
    """One candidate scheduler tick; never enables a scheduled task."""
    base = two.ActiveMarket

    class GatedMarket(base):
        def plan_entry(self, account, signal, t, rows, brief=None):
            if brief is None:
                if history_provider is not None:
                    from recognition_history_gate_v1 import record_context, record_decision
                    history=history_provider(signal,signal["received_at"])
                    ident=record_context(dispatch,account,signal,history)
                    record_decision(dispatch,ident,"NO_BRIEF","existing brief gate")
                return base.plan_entry(self, account, signal, t, rows, None)
            view = EntryView(self, base)
            try:
                result = scheduled_entry(view, dispatch, account, signal, rows, brief,
                    deadline_for(account, signal, t), usage_path, reserve_tokens, runner, history_provider, industry_provider)
                return result is True
            except Exception as exc:
                ident = account + ":" + signal["id"]
                if not self.db.execute("SELECT 1 FROM paper_decisions WHERE account=? AND id=?",
                                       (account, ident)).fetchone():
                    now = ts(dispatch.clock())
                    evidence = dict(mode="D0", signal_id=signal["id"], budget=0,
                                    gate_status="BLOCKED", reason_type=type(exc).__name__)
                    self.record(account, ident, now, signal["symbol"], "SKIP", 0,
                                "AI 研究閘門未通過，暫不進場", evidence)
                    self.journal(account, now, "ai_entry_blocked", evidence)
                return False

        def rotation_review(self, *args, **kwargs):
            # Never let a rotation bypass the entry gate.
            return None

        def rotation_buy(self, *args, **kwargs):
            return False

        def checkpoint(self, day, t):
            # The model may finish after the tick started.
            return super().checkpoint(day, max(ts(t), ts(dispatch.clock())))

    with _LOCK:
        two.ActiveMarket = GatedMarket
        try:
            result = two.tick(ledger, surface, inputs, clock)
        finally:
            two.ActiveMarket = base
        if outcome_provider is not None:
            if history_provider is None:
                raise ValueError("history provider required")
            from recognition_history_gate_v1 import sync_mature
            sync_mature(dispatch, history_provider.calendar, dispatch.clock(), outcome_provider)
        return result
