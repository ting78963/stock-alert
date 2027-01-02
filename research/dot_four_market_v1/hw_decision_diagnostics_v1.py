"""Isolated, append-only diagnostics for NEW exploratory evaluations. No orders."""
import hashlib
import json
import math
from datetime import datetime, time, timedelta, timezone
from fractions import Fraction
from pathlib import Path
import sqlite3
import sys

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent), str(HERE.parent / "dot_market_v2")]
from strategy_v2 import RULES, fingerprint, screen, dota_entry, hamilton_screen

SOURCES = {"RULES", "AI", "HUMAN", "PROXY"}
REASONS = {"BUY", "WAIT_PULLBACK", "WAIT_RESTRENGTHEN", "WAIT_UNCLASSIFIED", "SKIP",
           "BLOCKED_MARKET_DATA", "BLOCKED_RISK", "BLOCKED_TECHNICAL", "BLOCKED_DATA"}
VERSION = "dot-market-v2-diagnostic-v1.1:" + fingerprint()
TPE = timezone(timedelta(hours=8))


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def proxy_review(s, price):
    """Existing exploratory risk gates; never a Hamilton approval."""
    if hamilton_screen(s)["status"] != "REVIEW_REQUIRED":
        return "WAIT", 0, "TECHNICAL_GATES_NOT_READY"
    if not s["volume_ok"]:
        return "WAIT", 0, "PROXY_VOLUME_GATE"
    p, stop, target = Fraction(str(price)), Fraction(s["stop"]), Fraction(s["target"])
    risk, reward = p-stop, target-p
    if risk <= 0 or reward * RULES["reward_risk_den"] < risk * RULES["reward_risk_num"]:
        return "WAIT", 0, "PROXY_RISK_REWARD"
    qty = min(RULES["lot"], int(Fraction(RULES["risk_budget_cents"], 100) / risk) // 1000 * 1000)
    return ("BUY", qty, "EXPLORATORY_PROXY_REVIEW") if qty else ("WAIT", 0, "PROXY_RISK_BUDGET")


def ts(value):
    t = datetime.fromisoformat(value)
    if t.utcoffset() is None:
        raise ValueError("timezone required")
    return t


def market_context(bars, at, source=None, basis="UNKNOWN"):
    """Two completed, available index closes; never infer a missing direction."""
    cutoff = ts(at)
    unknown = dict(source=source, status="UNKNOWN", up=None, available_at=None)
    if not source or basis not in ("VERIFIED", "ASSUMED") or len(bars) != 2:
        return unknown
    try:
        ordered = sorted(bars, key=lambda b: ts(b["end_at"]))
        ends = [ts(b["end_at"]) for b in ordered]
        known = [ts(b["available_at"]) for b in ordered]
        closes = [float(b["close"]) for b in ordered]
        if (ends[0] >= ends[1] or any(b.get("complete") is not True for b in ordered)
            or len({b.get("kind") for b in ordered}) != 1
            or any(b.get("kind") not in ("DAILY", "MINUTE") for b in ordered)
            or any(b["kind"] == "DAILY" and end.astimezone(TPE).time() < time(13, 30)
                   for b, end in zip(ordered, ends))
            or any(not end <= avail <= cutoff for end, avail in zip(ends, known))
            or any(not math.isfinite(p) or p <= 0 for p in closes)):
            return unknown
        return dict(source=source, status=basis, up=closes[1] > closes[0],
                    available_at=max(known).isoformat())
    except (ValueError, TypeError, KeyError):
        return unknown


def evaluate(*, event_time, signal_id, signal_available_at, account_id, minute_k_cutoff, minute_available_at,
             data_basis, input_source_ref, history_available_at, history, day, price, market):
    """Run existing gates only. This function cannot place an order or call an AI."""
    at = ts(event_time)
    if (account_id not in ("DOTA", "DOTB") or not signal_id or not input_source_ref
        or data_basis not in ("VERIFIED", "EXPLORATORY_ASSUMPTION", "SYNTHETIC")
        or day != at.astimezone(TPE).date().isoformat()
        or not signal_available_at or ts(signal_available_at) > at
        or not history_available_at or ts(history_available_at) > at):
        raise ValueError("identity")
    if price is not None and (not math.isfinite(float(price)) or float(price) <= 0):
        raise ValueError("price")
    if minute_k_cutoff is not None:
        if not minute_available_at or not ts(minute_k_cutoff) <= ts(minute_available_at) <= at:
            raise ValueError("future or incomplete minute")
    elif minute_available_at is not None:
        raise ValueError("minute cutoff missing")
    if any(h["day"] >= day for h in history):
        raise ValueError("only prior complete daily bars")
    if market["status"] not in ("UNKNOWN", "VERIFIED", "ASSUMED"):
        raise ValueError("market status")
    if market["status"] != "UNKNOWN":
        if (not market.get("source") or not market.get("available_at") or
            ts(market["available_at"]) > at or type(market.get("up")) is not bool):
            raise ValueError("market availability")
    s = screen(history, day, price)
    gates = {k: v for k,v in s.get("gates", {}).items()}
    gates["volume_ok"] = s.get("volume_ok")
    gates["market_up"] = market.get("up") if market["status"] != "UNKNOWN" else None
    rr = None
    if s.get("stop") is not None and s.get("target") is not None and price is not None:
        p, stop, target = Fraction(str(price)), Fraction(s["stop"]), Fraction(s["target"])
        if p > stop:
            rr = float((target-p)/(p-stop))
    if s["status"] == "UNKNOWN":
        action, reason = "BLOCKED", "BLOCKED_DATA"
    elif s["status"] != "PASS":
        action, reason = "BLOCKED", "BLOCKED_TECHNICAL"
    elif account_id == "DOTA":
        if market["status"] == "UNKNOWN":
            action, reason = "BLOCKED", "BLOCKED_MARKET_DATA"
        else:
            a, _, _ = dota_entry(s, Fraction(str(price)), market["up"])
            action, reason = ("BUY", "BUY") if a == "BUY" else ("BLOCKED", "BLOCKED_RISK")
    else:
        a, _, why = proxy_review(s, price)
        action, reason = ("BUY", "BUY") if a == "BUY" else (
            "BLOCKED", "BLOCKED_RISK" if why in ("PROXY_RISK_REWARD", "PROXY_RISK_BUDGET")
            else "BLOCKED_TECHNICAL")
    return dict(event_time=event_time, signal_id=signal_id, signal_available_at=signal_available_at,
                account_id=account_id,
                market_context_source=market.get("source"), market_context_status=market["status"],
                market_context_available_at=market.get("available_at"),
                minute_k_cutoff=minute_k_cutoff, minute_available_at=minute_available_at,
                data_basis=data_basis, input_source_ref=input_source_ref, price=price,
                history_available_at=history_available_at, history_count=len(history),
                history_last_day=max((h["day"] for h in history), default=None),
                history_sha256=hashlib.sha256(canonical(history).encode()).hexdigest(),
                condition_results=gates, risk_reward=rr,
                reason_code=reason, action=action,
                decision_source="RULES" if account_id == "DOTA" else "PROXY",
                decision_version=VERSION, execution="NONE")


class Journal:
    """Separate database; repeated identical events are no-ops, conflicts fail."""
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("""CREATE TABLE IF NOT EXISTS diagnostics(
            event_id TEXT PRIMARY KEY,event_time TEXT NOT NULL,signal_id TEXT NOT NULL,
            account_id TEXT NOT NULL,reason_code TEXT NOT NULL,decision_source TEXT NOT NULL,
            decision_version TEXT NOT NULL,payload TEXT NOT NULL,sha256 TEXT NOT NULL)""")
        self.db.commit()

    def append(self, record):
        if record["decision_source"] not in SOURCES or record["reason_code"] not in REASONS:
            raise ValueError("diagnostic schema")
        ts(record["event_time"])
        ident = [record[k] for k in ("event_time", "signal_id", "account_id", "decision_version", "decision_source")]
        event_id = hashlib.sha256(canonical(ident).encode()).hexdigest()
        payload = canonical(record)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with self.db:
            old = self.db.execute("SELECT sha256 FROM diagnostics WHERE event_id=?", (event_id,)).fetchone()
            if old and old[0] != digest:
                raise ValueError("diagnostic conflict")
            self.db.execute("INSERT OR IGNORE INTO diagnostics VALUES (?,?,?,?,?,?,?,?,?)",
                (event_id,record["event_time"],record["signal_id"],record["account_id"],
                 record["reason_code"],record["decision_source"],record["decision_version"],payload,digest))
        return event_id

    def close(self):
        self.db.close()
