"""Pure offline execution eligibility gate; not a fill or ledger writer.
Source adapters must verify evidence independently. No network or DB access.
"""
from money_flow_dual_replay_v1 import ts, local_day

def execution_candidate(*, decision, observation, as_of):
    """Reject unknown liquidity, limit locks and noncausal observations.
    A passing quote is only a candidate, never proof of actual execution.
    """
    if decision["action"] not in ("BUY", "SELL"):
        return "NO_ORDER"
    if decision["symbol"] != observation.get("symbol"):
        return "WRONG_SYMBOL"
    required = ("traded_at", "available_at", "source_evidence", "price_cents",
                "executable_shares", "limit_locked", "side")
    if any(observation.get(k) is None or observation.get(k) in ("", "UNKNOWN") for k in required):
        return "UNKNOWN"
    d, t, a, end = map(ts, (decision["at"], observation["traded_at"],
                            observation["available_at"], as_of))
    if not d < t <= a <= end or local_day(d) != local_day(t):
        return "OUTSIDE_WINDOW"
    if observation["limit_locked"] is not False:
        return "LIMIT_LOCK"
    if observation["side"] != ("ASK" if decision["action"] == "BUY" else "BID"):
        return "WRONG_SIDE"
    for value in (decision["shares"], observation["price_cents"], observation["executable_shares"]):
        if type(value) is not int or value <= 0:
            return "UNKNOWN"
    if observation["executable_shares"] < decision["shares"]:
        return "INSUFFICIENT_LIQUIDITY"
    return "CANDIDATE_ONLY"
