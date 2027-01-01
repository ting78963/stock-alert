"""Durable, deadline-bound proposal dispatch. Never retries an uncertain call.

This is an opt-in research adapter. A scheduler may call it only after a
verified snapshot is available. It never edits a prior trade.
"""
import json
import sqlite3
from copy import deepcopy
from datetime import datetime

from ai_research_runner_v1 import run
from ai_trade_gate_v1 import apply_entry, snapshot
from engine import at, canon, digest, ts
from governance_v1 import require, utcnow


class Dispatch:
    def __init__(self, path, clock=utcnow):
        self.clock = clock
        self.db = sqlite3.connect(path, timeout=15)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS attempts (
          key TEXT, stage TEXT, at TEXT, body TEXT, PRIMARY KEY(key,stage));
        CREATE TRIGGER IF NOT EXISTS attempts_u BEFORE UPDATE ON attempts
          BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS attempts_d BEFORE DELETE ON attempts
          BEGIN SELECT RAISE(ABORT,'append only'); END;
        """)

    def close(self):
        self.db.close()

    def get(self, key, stage):
        row = self.db.execute("SELECT body FROM attempts WHERE key=? AND stage=?",
                              (key, stage)).fetchone()
        return json.loads(row[0]) if row else None

    def add(self, key, stage, body):
        self.db.execute("INSERT INTO attempts VALUES (?,?,?,?)",
                        (key, stage, self.clock(), canon(body)))
        self.db.commit()

    def decide(self, context, deadline_at, usage_path, reserve_tokens, runner=run):
        require(context.get("task") == "TRADE_PROPOSAL" and context.get("timeline") == "FORWARD"
                and context.get("account") in ("A2", "B2"), "forward scope")
        signal = context["snapshot"]["signal"]
        deadline = ts(deadline_at)
        now = ts(self.clock())
        require(ts(context["available_at"]) <= now < deadline <= at(signal["day"], "13:30:00"),
                "decision deadline")
        seconds = min(180, int((datetime.fromisoformat(deadline) -
                               datetime.fromisoformat(now)).total_seconds()))
        require(seconds >= 1, "decision deadline")
        key = digest([context["timeline"], context["account"], context["event_id"]])
        h = digest(context)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            start = self.get(key, "START")
            if start:
                require(start["context_sha256"] == h and start["deadline_at"] == deadline,
                        "dispatch snapshot conflict")
                result = self.get(key, "RESULT")
                self.db.commit()
                require(result is not None, "prior attempt blocked or uncertain")
                require(ts(result["completed_at"]) <= deadline, "late result")
                return result
            self.db.execute("INSERT INTO attempts VALUES (?,?,?,?)",
                            (key, "START", now, canon(dict(context_sha256=h,
                             deadline_at=deadline, context=context))))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        try:
            response = runner(context, "intraday", usage_path, reserve_tokens=reserve_tokens,
                              timeout_seconds=seconds)
            completed = ts(self.clock())
            require(completed < deadline, "late result")
            result = dict(context_sha256=h, completed_at=completed,
                          result=response["result"], run_id=response["id"])
            self.add(key, "RESULT", result)
            return result
        except Exception as exc:
            self.add(key, "BLOCKED", dict(reason=type(exc).__name__))
            raise


def apply_once(market, context, proposal, signal, rows, brief, deadline_at, clock=utcnow):
    now = ts(clock())
    require(now < ts(deadline_at), "decision deadline")
    account = context["account"]
    ident = account + ":" + signal["id"]
    exists = market.db.execute("SELECT 1 FROM paper_decisions WHERE account=? AND id=?",
                               (account, ident)).fetchone()
    if exists:
        return "ALREADY_RECORDED"
    return apply_entry(market, context, proposal, signal, rows, brief, now)


def scheduled_entry(market, dispatch, account, signal, rows, brief, deadline_at,
                    usage_path, reserve_tokens, runner=run, history_provider=None, industry_provider=None):
    """One research tick, safe to call again after a scheduler restart.

    Installation is deliberately separate. The caller supplies only as-of
    evidence and a pre-sealed deadline. Execution remains in the paper engine.
    """
    ident = account + ":" + signal["id"]
    if market.db.execute("SELECT 1 FROM paper_decisions WHERE account=? AND id=?",
                         (account, ident)).fetchone():
        return "ALREADY_RECORDED"
    require(brief is not None, "brief unavailable")
    now = dispatch.clock()
    history=None
    history_id=None
    if history_provider is not None:
        from recognition_history_gate_v1 import record_context
        history=history_provider(signal,signal["received_at"])
        history_id=record_context(dispatch,account,signal,history)
    industry=industry_provider(signal,signal["received_at"]) if industry_provider else None
    current = snapshot(market, account, signal, rows, brief, now, "FORWARD", history, industry)
    require(ts(now) < ts(deadline_at) <= at(signal["day"], "13:30:00"), "decision deadline")
    # Avoid a model call when the deterministic risk engine already rejects.
    old_pending = deepcopy(market.pending[account])
    market.db.execute("SAVEPOINT risk_preview")
    try:
        eligible = market.plan_entry(account, signal, now, rows, brief)
    finally:
        market.db.execute("ROLLBACK TO risk_preview")
        market.db.execute("RELEASE risk_preview")
        market.pending[account] = old_pending
    if not eligible:
        market.plan_entry(account, signal, now, rows, brief)
        if history_id:
            from recognition_history_gate_v1 import record_decision
            record_decision(dispatch,history_id,"RISK_REJECTED","existing risk gate")
        return "RISK_REJECTED"
    key = digest(["FORWARD", account, signal["id"]])
    prior = dispatch.get(key, "START")
    if prior:
        old = prior["context"]
        require(old["snapshot_sha256"] == current["snapshot_sha256"], "dispatch snapshot conflict")
        current = old
    proposal = dispatch.decide(current, deadline_at, usage_path, reserve_tokens, runner)
    result=apply_once(market, current, proposal, signal, rows, brief, deadline_at, dispatch.clock)
    if history_id:
        from recognition_history_gate_v1 import record_decision
        record_decision(dispatch,history_id,proposal["result"]["decision"],
                        proposal["result"]["reason"],proposal.get("run_id"))
    return result
