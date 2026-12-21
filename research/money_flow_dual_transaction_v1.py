"""Research proxy transactions only; requires independently verified source adapter.
Never invoke on production or live paper accounts.
"""
from money_flow_dual_replay_v1 import verify_commitment, PointInTime, ts, local_day, digest, ACCOUNTS
from money_flow_dual_fill_v1 import simulate_fill
from money_flow_signal_archive_v1 import canonical
import json

def execute_proxy(accounts, *, account, seal, engine_sha256, expected_sha256,
                  decision, evidence_rows, observations, as_of):
    body=verify_commitment(seal,engine_sha256=engine_sha256,expected_sha256=expected_sha256)
    if account not in ACCOUNTS:
        raise ValueError("invalid account")
    at=ts(decision["at"])
    end=ts(as_of)
    if not body["locked_at"]<at<=end or local_day(at).isoformat()!=body["trade_day"] or local_day(end)!=local_day(at):
        raise ValueError("outside sealed session")
    if decision["action"] not in ("BUY","SELL"):
        raise ValueError("actionable decision required")
    ident=decision["id"]
    if not isinstance(ident,str) or not ident:
        raise ValueError("decision id required")
    visible=PointInTime(evidence_rows).before(at)
    refs=decision["entry_refs"]
    if not isinstance(refs,list) or not refs or not set(refs)<= {r["id"] for r in visible}:
        raise ValueError("missing causal evidence")
    if not any(r["id"] in refs and r.get("symbol")==decision["symbol"] for r in visible):
        raise ValueError("missing symbol evidence")
    policy=body["common_rules"]["cost_policy"]
    intent=canonical(dict(decision=decision,seal=expected_sha256,account=account))
    db=accounts._db
    db.execute("BEGIN IMMEDIATE")
    try:
        old=db.execute("SELECT intent FROM paper_decisions WHERE account=? AND id=?",(account,ident)).fetchone()
        if old:
            if old[0]!=intent:
                raise ValueError("immutable decision conflict")
            result=db.execute("SELECT detail FROM paper_results WHERE account=? AND id=?",(account,ident)).fetchone()
            if result is None:
                raise ValueError("incomplete transaction")
            db.commit()
            return json.loads(result[0])
        accounts._accounts[account]._chronology(at)
        result=simulate_fill(decision,observations,accounts.state(account),as_of=end,cost_policy=policy)
        evidence=canonical(dict(refs=refs,rows=[r for r in visible if r["id"] in refs],
                                max_available_at=max(r["available_at"] for r in visible if r["id"] in refs)))
        db.execute("INSERT INTO paper_decisions VALUES (?,?,?,?,?,?,?,?)",
                   (account,ident,at,decision["symbol"],decision["action"],decision["shares"],intent,evidence))
        db.execute("INSERT INTO paper_results VALUES (?,?,?,?,?)",
                   (account,ident,end,result["status"],canonical(result)))
        db.commit()
        return result
    except BaseException:
        db.rollback()
        raise
