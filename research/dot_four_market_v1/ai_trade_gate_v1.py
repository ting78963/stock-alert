"""Opt-in entry adapter. Existing risk rules remain authoritative.

Run proposals outside the market loop. Apply only to the exact unchanged
snapshot after completion. Missing or rejected proposals cannot create orders.
This adapter never executes a fill or changes the sealed strategy.
"""
from copy import deepcopy

from autonomous_research_v1 import validate_proposal
from ai_research_runner_v1 import run
from engine import at, digest, ts
from governance_v1 import require, utcnow


def snapshot(market, account, signal, rows, brief, observed_at, timeline, recognition_history=None, industry_context=None):
    require(account in ("A2", "B2") and timeline in ("FORWARD", "HISTORICAL"), "scope")
    observed_at = ts(observed_at)
    require(at(signal["day"], "09:00:00") <= ts(signal["received_at"]) <= observed_at
            < at(signal["day"], "13:30:00"), "outside signal session")
    require(all(r.get("source_ref") and r.get("available_at")
                and at(r["day"], "13:30:00") <= ts(r["available_at"]) <= observed_at
                and r["day"] < signal["day"] and r.get("symbol") == signal["symbol"]
                for r in rows), "future or unverified bars")
    require(brief is None or (brief.get("source_ref") and brief.get("sha256")
            and brief.get("available_at") and ts(brief["available_at"]) < at(signal["day"], "09:00:00")
            and ts(brief["available_at"]) <= observed_at),
            "future or unverified brief")
    state = market.state(account)
    body = deepcopy(dict(signal=signal, bars=rows, brief=brief, state=state,
                         pending=market.pending[account], strategy=market.version(account)))
    if recognition_history is not None:
        from recognition_history_v1 import verify_history
        verify_history(recognition_history,signal["symbol"],signal["received_at"])
        body["recognition_history"]=deepcopy(recognition_history)
    if industry_context is not None:
        from industry_context_v1 import verify_industry
        verify_industry(industry_context,signal["symbol"],signal["received_at"])
        body["industry_context"]=deepcopy(industry_context)
    return dict(account=account, timeline=timeline, event_id=signal["id"],
                available_at=observed_at, task="TRADE_PROPOSAL",
                snapshot_sha256=digest(body), snapshot=body,
                instruction="Choose BUY or SKIP only within existing risk limits. "
                "Assess evidence and uncertainties. Never infer missing prices or fills.")


def propose(context, usage_path, reserve_tokens=20000, runner=run):
    require(context.get("task") == "TRADE_PROPOSAL", "trade context")
    require(context.get("timeline") == "FORWARD", "historical AI needs a virtual-time contract")
    result = runner(context, "intraday", usage_path, reserve_tokens=reserve_tokens)
    return dict(context_sha256=digest(context), completed_at=utcnow(),
                result=result["result"], run_id=result["id"])


def apply_entry(market, context, proposal, signal, rows, brief, decision_at):
    """Use the existing entry engine, with an additional AI veto.

    A savepoint removes the tentative entry if the AI vetoes. No completed
    transaction or previously recorded decision is modified.
    """
    a = context["account"]
    fresh = snapshot(market, a, signal, rows, brief, decision_at, context["timeline"],
                     context["snapshot"].get("recognition_history"),context["snapshot"].get("industry_context"))
    require(fresh["snapshot_sha256"] == context["snapshot_sha256"]
            and fresh["event_id"] == context["event_id"], "snapshot changed")
    result = validate_proposal(context, proposal, decision_at, ("BUY", "SKIP"))
    require(proposal.get("run_id"), "run evidence required")
    old_pending = deepcopy(market.pending[a])
    market.db.execute("SAVEPOINT ai_entry")
    try:
        eligible = market.plan_entry(a, signal, decision_at, rows, brief)
        if eligible and result["decision"] == "SKIP":
            market.db.execute("ROLLBACK TO ai_entry")
            market.pending[a] = old_pending
            ident = a + ":" + signal["id"]
            reason = "AI研究判斷暫不進場"
            evidence = dict(mode="D0", signal_id=signal["id"], budget=0,
                            ai_run_id=proposal["run_id"], ai_reason=result["reason"],
                            snapshot_sha256=context["snapshot_sha256"])
            market.record(a, ident, decision_at, signal["symbol"], "SKIP", 0, reason, evidence)
            market.journal(a, decision_at, "ai_entry_review", dict(**evidence, action="SKIP"))
            eligible = False
        else:
            market.journal(a, decision_at, "ai_entry_review",
                           dict(run_id=proposal["run_id"], action="BUY" if eligible else "RISK_REJECTED",
                                snapshot_sha256=context["snapshot_sha256"], reason=result["reason"]))
        market.db.execute("RELEASE ai_entry")
        return eligible
    except BaseException:
        market.db.execute("ROLLBACK TO ai_entry")
        market.db.execute("RELEASE ai_entry")
        market.pending[a] = old_pending
        raise
