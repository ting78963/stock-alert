"""Offline primitives only. No broker, HTTP, scheduling, or live DB access.

A digest verifies content, not when it was committed. An external, trusted
pre-open commitment receipt and a verified source adapter are still required.
"""
from datetime import date, datetime, time
from hashlib import sha256
import json
import re
from zoneinfo import ZoneInfo

from money_flow_signal_archive_v1 import canonical, stamp

VERSION = "dual-replay-foundation-v1"
TAIPEI = ZoneInfo("Asia/Taipei")
ACCOUNTS = ("DOTA", "DOTB")
HEX64 = re.compile(r"[0-9a-f]{64}")


def digest(value):
    return sha256(canonical(value).encode("utf-8")).hexdigest()


def clone(value):
    return json.loads(canonical(value))


def ts(value):
    return stamp(value)


def local_day(value):
    return datetime.fromisoformat(ts(value)).astimezone(TAIPEI).date()


def require_date(value):
    d = date.fromisoformat(value)
    if d.isoformat() != value:
        raise ValueError("invalid trade date")
    return d


def check_digest(value):
    if not isinstance(value, str) or not HEX64.fullmatch(value):
        raise ValueError("invalid SHA256")
    return value


def build_commitment(*, trade_day, locked_at, engine_sha256, seed,
                     common_rules, accounts, prior_manifest):
    """A candidate seal, not proof of pre-open publication.

    prior_manifest lists immutable source objects with proven availability
    before lock. Today's captured input is NOT part of this pre-open manifest.
    """
    day = require_date(trade_day)
    opening = ts(datetime.combine(day, time(9), TAIPEI))
    locked = ts(locked_at)
    if locked >= opening:
        raise ValueError("commitment is not before open")
    if type(seed) is not int:
        raise ValueError("integer seed required")
    if set(accounts) != set(ACCOUNTS):
        raise ValueError("exactly DOTA and DOTB required")
    if not isinstance(common_rules, dict) or not common_rules:
        raise ValueError("common rules must be explicit")
    snapshot = {}
    for account in ACCOUNTS:
        config = accounts[account]
        if set(config) != {"strategy", "knowledge"} or not isinstance(config["strategy"], dict):
            raise ValueError("explicit strategy and knowledge required")
        if not isinstance(config["knowledge"], list):
            raise ValueError("knowledge must be a list")
        ids = set()
        for k in config["knowledge"]:
            if not isinstance(k["id"], str) or not k["id"] or k["id"] in ids:
                raise ValueError("invalid or duplicate knowledge id")
            ids.add(k["id"])
            if k["status"] != "validated":
                raise ValueError("unvalidated knowledge")
            if not ts(k["data_cutoff"]) <= ts(k["available_at"]) < locked:
                raise ValueError("knowledge unavailable at lock")
        snapshot[account] = clone(config)
    if not isinstance(prior_manifest, list):
        raise ValueError("prior manifest required")
    for row in prior_manifest:
        check_digest(row["sha256"])
        if ts(row["available_at"]) >= locked:
            raise ValueError("prior artifact unavailable at lock")
    body = clone({
        "version": VERSION, "trade_day": trade_day, "locked_at": locked,
        "engine_sha256": check_digest(engine_sha256), "seed": seed,
        "common_rules": common_rules, "accounts": snapshot,
        "prior_manifest": prior_manifest,
    })
    return {"body": body, "sha256": digest(body)}


def verify_commitment(seal, *, engine_sha256, expected_sha256):
    """expected_sha256 must come from independent pre-open evidence."""
    check_digest(expected_sha256)
    if set(seal) != {"body", "sha256"}:
        raise ValueError("malformed seal")
    body = seal["body"]
    if digest(body) != seal["sha256"] or seal["sha256"] != expected_sha256:
        raise ValueError("commitment digest mismatch")
    if body["engine_sha256"] != check_digest(engine_sha256):
        raise ValueError("engine digest mismatch")
    if body["version"] != VERSION:
        raise ValueError("engine version mismatch")
    rebuilt = build_commitment(**{k: v for k, v in body.items() if k != "version"})
    if rebuilt != seal:
        raise ValueError("noncanonical or invalid commitment")
    return clone(body)


class PointInTime:
    """Normalize independently proven observations; quarantine UNKNOWN.

    Adapter must independently substantiate source evidence and actual receive
    time. This class cannot establish authenticity of supplied timestamps.
    Duplicate immutable IDs conflict rather than silently replacing history.
    """
    def __init__(self, rows):
        known = {}
        unknown = set()
        unknown_rows = {}
        for raw in rows:
            row = clone(raw)
            ident = row["id"]
            if not isinstance(ident, str) or not ident:
                raise ValueError("immutable observation id required")
            if row.get("available_at") in (None, "", "UNKNOWN") or not row.get("source_evidence"):
                if ident in known:
                    raise ValueError("conflicting evidence for immutable ID")
                if ident in unknown_rows and unknown_rows[ident] != row:
                    raise ValueError("conflicting unknown observation ID")
                unknown.add(ident)
                unknown_rows[ident] = row
                continue
            row["available_at"] = ts(row["available_at"])
            row["event_time"] = ts(row["event_time"])
            if row["event_time"] > row["available_at"]:
                raise ValueError("observation available before event")
            if row.get("kind") == "signal":
                # Missing source timestamps are never filled with event_time.
                if any(row.get(k) in (None, "", "UNKNOWN")
                       for k in ("signal_at", "published_at", "received_at")):
                    if ident in known:
                        raise ValueError("conflicting evidence for immutable ID")
                    if ident in unknown_rows and unknown_rows[ident] != row:
                        raise ValueError("conflicting unknown observation ID")
                    unknown.add(ident)
                    unknown_rows[ident] = row
                    continue
                for key in ("signal_at", "published_at", "received_at"):
                    row[key] = ts(row[key])
                if not (row["event_time"] == row["signal_at"] <= row["published_at"]
                        <= row["received_at"] <= row["available_at"]):
                    raise ValueError("inconsistent signal timestamps")
            if ident in unknown or (ident in known and known[ident] != row):
                raise ValueError("conflicting immutable observation ID")
            known[ident] = row
        self._rows = tuple(sorted(known.values(), key=lambda x: (x["available_at"], x["id"])))
        self._unknown = tuple(sorted(unknown))

    def unknown_ids(self):
        return self._unknown

    def before(self, decision_time):
        cutoff = ts(decision_time)
        day = local_day(cutoff)
        return clone([x for x in self._rows
                      if x["available_at"] < cutoff
                      # No full D0 OHLC in an intraday decision view.
                      and not (x.get("kind") == "daily_ohlc"
                               and local_day(x["event_time"]) >= day)])


def replay_views(seal, rows, times, *, engine_sha256, expected_sha256):
    """Deterministic, isolated data views. NOT strategy execution or fills."""
    body = verify_commitment(seal, engine_sha256=engine_sha256,
                             expected_sha256=expected_sha256)
    data = PointInTime(rows)
    cutoffs = sorted({ts(t) for t in times})
    for t in cutoffs:
        if local_day(t).isoformat() != body["trade_day"] or t <= body["locked_at"]:
            raise ValueError("decision outside sealed session")
        visible = data.before(t)
        for account in ACCOUNTS:
            view = {
                "account": account, "decision_time": t,
                "strategy_hash": expected_sha256, "seed": body["seed"],
                "common_rules": clone(body["common_rules"]),
                "account_policy": clone(body["accounts"][account]),
                "observations": clone(visible),
                "max_available_at": max((x["available_at"] for x in visible), default=None),
            }
            yield view


def signal_age(signal_day, current_day, trading_days):
    """D0 is original signal session, independent of adds/partial fills.

    Calendar must be verified and complete. This does not implement holdings.
    """
    days = [require_date(d) for d in trading_days]
    if days != sorted(set(days)):
        raise ValueError("calendar not strictly ordered")
    s, c = require_date(signal_day), require_date(current_day)
    if s > c or s not in days or c not in days:
        raise ValueError("signal or current session missing from calendar")
    return days.index(c) - days.index(s)
