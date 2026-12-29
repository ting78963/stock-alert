"""Compatible dashboard view; retired accounts are referenced, never rewritten."""
from dashboard_v1 import snapshot as original_snapshot

ACTIVE = ("A2", "B2")


def snapshot(path, timeline, heartbeat=None):
    d = original_snapshot(path, timeline, heartbeat)
    d["accounts"] = {a: d["accounts"][a] for a in ACTIVE}
    for field, value in list(d.items()):
        if isinstance(value, list):
            d[field] = [r for r in value if not isinstance(r, dict)
                        or "account" not in r or r["account"] in ACTIVE]
    d["last_decision_at"] = max((r["at"] for r in d.get("decisions", []) if r.get("at")), default=None)
    d["trade_day"] = max((r["trade_day"] for r in d["accounts"].values() if r.get("trade_day")), default=None)
    d["display_names"] = {"A2": "DOTA", "B2": "DOTB"}
    d["archived_accounts"] = ["A1", "B1"]
    d["policy"] = "dot-two-account-v1"
    return d
