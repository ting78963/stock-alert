"""Scoped, append-only DOT reflection and decision proposal journal.

Model output is never a fill or a modification of a sealed ledger. A caller
must independently verify the execution contract and risk rules.
"""
import argparse
import json
import sqlite3
from pathlib import Path

from engine import canon, digest, ts
from governance_v1 import require, utcnow
from ai_research_runner_v1 import run

ACCOUNTS = ("A2", "B2")


def reflection_context(ledger, account, timeline, decision_id, now=None):
    require(account in ACCOUNTS and timeline in ("FORWARD", "HISTORICAL"), "scope")
    now = ts(now or utcnow())
    db = sqlite3.connect(Path(ledger).resolve().as_uri() + "?mode=ro", uri=True)
    db.execute("PRAGMA query_only=ON")
    try:
        cfg = db.execute("SELECT payload FROM dot_config WHERE id='timeline'").fetchone()
        require(cfg and json.loads(cfg[0]).get("type") == timeline, "ledger timeline mismatch")
        row = db.execute("SELECT at,symbol,action,intent FROM paper_decisions "
                         "WHERE account=? AND id=?", (account, decision_id)).fetchone()
        require(row and ts(row[0]) <= now, "decision unavailable")
        results = [dict(at=ts(t), status=s, detail=json.loads(d))
                   for t, s, d in db.execute(
                       "SELECT at,status,detail FROM paper_results WHERE account=? AND id=?",
                       (account, decision_id)) if ts(t) <= now]
        return dict(account=account, timeline=timeline, event_id=decision_id,
                    available_at=now, task="RETROSPECTIVE_REFLECTION",
                    decision=dict(at=ts(row[0]), symbol=row[1], action=row[2],
                                  intent=json.loads(row[3])),
                    results=results,
                    instruction="Review only this account's recorded decision. Propose a "
                    "falsifiable research hypothesis, counterexample and evidence gaps. "
                    "Do not revise trades or infer missing prices. Return decision, reason, "
                    "evidence and uncertainties; include hypothesis and refutation in reason.")
    finally:
        db.close()


def validate_proposal(context, proposal, decision_at, allowed):
    """Fail closed for stale, cross-account, future or unapproved proposals."""
    require(proposal.get("context_sha256") == digest(context), "context mismatch")
    require(context.get("task") == "TRADE_PROPOSAL", "reflection is not a trade")
    require(context["account"] in ACCOUNTS and context["timeline"] in ("FORWARD", "HISTORICAL"), "scope")
    require(ts(context["available_at"]) <= ts(proposal["completed_at"]) <= ts(decision_at), "future proposal")
    result = proposal["result"]
    require(result.get("decision") in allowed and result.get("reason")
            and "evidence" in result and "uncertainties" in result, "action not permitted")
    return result


class Journal:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=15)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS records
        (id TEXT, stage TEXT, at TEXT, body TEXT, PRIMARY KEY(id,stage));
        CREATE TRIGGER IF NOT EXISTS records_u BEFORE UPDATE ON records
        BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS records_d BEFORE DELETE ON records
        BEGIN SELECT RAISE(ABORT,'append only'); END;
        """)

    def append(self, key, stage, body):
        self.db.execute("INSERT INTO records VALUES (?,?,?,?)", (key, stage, utcnow(), canon(body)))
        self.db.commit()

    def close(self):
        self.db.close()


def reflect(context, journal_path, usage_path, reserve_tokens=12000, runner=run, attempt_version="v1"):
    require(context.get("task") == "RETROSPECTIVE_REFLECTION", "reflection scope")
    # The observation time is not part of the deduplication key.
    key = digest([attempt_version, context["timeline"], context["account"], context["event_id"],
                  context["decision"], context["results"]])
    journal = Journal(journal_path)
    try:
        # An interrupted attempt remains reserved for manual review, avoiding duplicate calls.
        journal.append(key, "START", dict(context=context, context_sha256=digest(context)))
        try:
            result = runner(context, "reflection", usage_path, reserve_tokens=reserve_tokens)
            journal.append(key, "RESULT", result)
            return result
        except Exception as exc:
            journal.append(key, "BLOCKED", dict(reason=type(exc).__name__))
            raise
    finally:
        journal.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("ledger", "account", "timeline", "decision-id", "journal", "usage"):
        p.add_argument("--" + key, required=True)
    p.add_argument("--authorize-chatgpt-run", action="store_true", required=True)
    a = p.parse_args()
    ctx = reflection_context(a.ledger, a.account, a.timeline, a.decision_id)
    result = reflect(ctx, a.journal, a.usage)
    print(canon(dict(status=result["status"], id=result["id"], usage=result["usage"])))
