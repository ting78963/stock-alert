"""Pure simulated fill calculation, not actual execution or persistent writer.
Only independently verified observations may be supplied by a source adapter.
"""
from money_flow_dual_execution_v1 import execution_candidate
from money_flow_dual_replay_v1 import ts, digest
from datetime import datetime, time
from zoneinfo import ZoneInfo

def simulate_fill(decision, observations, state, *, as_of, cost_policy):
    if decision["action"] not in ("BUY","SELL"):
        return {"status":"NO_ORDER"}
    if set(cost_policy)!={"version","buy_bps","sell_bps","minimum_cents"}:
        raise ValueError("explicit common cost policy required")
    if not isinstance(cost_policy["version"],str) or not cost_policy["version"]:
        raise ValueError("cost version required")
    for k in ("buy_bps","sell_bps","minimum_cents"):
        if type(cost_policy[k]) is not int or cost_policy[k]<0:
            raise ValueError("invalid cost policy")
    candidates=[]
    for row in observations:
        if execution_candidate(decision=decision,observation=row,as_of=as_of)!="CANDIDATE_ONLY":
            continue
        t=datetime.fromisoformat(ts(row["traded_at"])).astimezone(ZoneInfo("Asia/Taipei")).time()
        if not time(9)<=t<=time(13,30):
            continue
        candidates.append(row)
    if not candidates:
        return {"status":"UNKNOWN_OR_UNFILLED"}
    row=min(candidates,key=lambda r:(ts(r["available_at"]),ts(r["traded_at"]),digest(r)))
    qty=decision["shares"]
    price=row["price_cents"]
    amount=qty*price
    buy=decision["action"]=="BUY"
    bps=cost_policy["buy_bps" if buy else "sell_bps"]
    cost=max(cost_policy["minimum_cents"],(amount*bps+9999)//10000)
    delta=(-amount if buy else amount)-cost
    share_delta=qty if buy else -qty
    symbol=decision["symbol"]
    if state["cash_cents"]+delta<0:
        return {"status":"REJECTED_CAPITAL"}
    if state["positions"].get(symbol,0)+share_delta<0:
        return {"status":"REJECTED_POSITION"}
    return dict(status="SIMULATED_FILL",symbol=symbol,shares=qty,price_cents=price,
        cost_cents=cost,cash_delta_cents=delta,share_delta=share_delta,
        traded_at=ts(row["traded_at"]),available_at=ts(row["available_at"]),
        observation_hash=digest(row),decision_hash=digest(decision),
        cost_policy_hash=digest(cost_policy),model="conservative-quote-proxy-v1")
