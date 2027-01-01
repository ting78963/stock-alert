"""Offline TEST_SIGNAL_PROXY replay of an authorized local archive. No network.

Uses the frozen CloseMarket engine. Retrospective minute opens are observations
for execution research only, never decision features or proof of a fill.
Missing historical availability, brief, or status cannot be manufactured.
"""
import argparse
import hashlib
import json
import math
import tarfile
from datetime import datetime, timedelta
from pathlib import Path

from engine import TZ, at, cents, digest, ts
from forward import calendar_2026
from policy_close_v2 import CloseMarket, POLICY
from run_four import simulate


def clock(day, value):
    if not isinstance(value, str):
        raise ValueError("missing clock")
    return datetime.fromisoformat(day + "T" + value).replace(tzinfo=TZ)


def load_archive(path):
    events, trajectories = [], {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            if not member.isfile() or not member.name.endswith(".json"):
                continue
            if "signal_event" not in member.name and "trajectory_v1" not in member.name:
                continue
            if member.size > 10 * 1024 * 1024:
                continue
            raw = archive.extractfile(member).read()
            doc = json.loads(raw)
            if not isinstance(doc, dict):
                continue
            h = hashlib.sha256(raw).hexdigest()
            if doc.get("schema") == "f15_trajectory_v1" and "identity" in doc:
                i = doc["identity"]
                key = (i["date"], str(i["stock_id"]).zfill(4), i["signal_class"])
                if key in trajectories:
                    raise ValueError("duplicate trajectory")
                trajectories[key] = (doc, h)
            elif "signal_event" in member.name and doc.get("dry_run") is True:
                events.append((doc, h))
    return events, trajectories


def prepare(events, trajectories):
    signals, evidence, seen = [], [], set()
    for e, source_hash in events:
        day, sym, kind = e["date"], str(e["stock_id"]).zfill(4), e["signal_class"]
        if kind not in ("P1", "A", "B", "C"):
            continue
        key = (day, sym, kind)
        if key in seen:
            raise ValueError("duplicate test signal")
        seen.add(key)
        recognition = clock(day, e["recognition_time"])
        known = clock(day, e["live_known_time"])
        through = clock(day, e["signal_emitted_at_feed_through"])
        if known < recognition or through < recognition:
            raise ValueError("inconsistent test clock")
        # The feed-through minute must finish before its contents can be used.
        decision = max(known, through + timedelta(minutes=1))
        if not clock(day, "09:00:00") <= decision < clock(day, "13:30:00"):
            continue
        ident = "test:" + digest([day, sym, kind, source_hash])
        price = e.get("recognition_price")
        gain = e.get("recognition_gain_pct")
        if not isinstance(price, (float, int)) or not math.isfinite(price) or price <= 0:
            price = None
        if not isinstance(gain, (float, int)) or not math.isfinite(gain):
            gain = None
        signals.append(dict(id=ident, symbol=sym, name=e.get("stock_name") or "UNKNOWN",
            day=day, signal_at=ts(recognition), published_at=None, received_at=ts(decision),
            price_cents=cents(price) if price else None, gain_pct=gain, signal_class=kind))
        item = dict(signal_id=ident, source_mode="TEST_SIGNAL_PROXY",
            signal_sha256=source_hash, recorded_live_known_time=ts(known),
            recorded_feed_through=ts(through), decision_at=ts(decision),
            received_at_basis="TEST_CLOCK_PROXY_NOT_LIVE_RECEIPT",
            execution="UNKNOWN", source_availability="RETROSPECTIVE_ONLY")
        trajectory = trajectories.get(key)
        if trajectory:
            doc, h = trajectory
            choices = []
            for row in doc.get("trajectory_raw_1m") or []:
                try:
                    market = clock(day, row["minute"] + ":00")
                    px = row["open"]
                    if decision < market < clock(day, "13:30:00") and cents(px) > 0:
                        choices.append((market, px))
                except (KeyError, TypeError, ValueError, ArithmeticError):
                    continue
            if choices:
                market, px = min(choices, key=lambda v: v[0])
                item.update(next_minute_open=px, market_at=ts(market),
                    trajectory_sha256=h, trajectory_built_at=doc.get("built_at_taipei"),
                    execution="PRICE_PROXY_ONLY_NO_FILL_EVIDENCE")
        evidence.append(item)
    return sorted(signals, key=lambda s: (s["received_at"], s["id"])), evidence


def replay(archive, output):
    events, trajectories = load_archive(archive)
    signals, evidence = prepare(events, trajectories)
    if not signals:
        raise ValueError("no test signals")
    first, last = min(s["day"] for s in signals), max(s["day"] for s in signals)
    calendar = calendar_2026(first)
    days = [d for d in calendar["days"] if d <= last]
    if any(s["day"] not in days for s in signals):
        raise ValueError("unverified session")
    output = Path(output)
    output.mkdir(parents=False, exist_ok=False)
    summary = dict(schema="dot.historical-test-proxy.v1", source_mode="TEST_SIGNAL_PROXY",
        days=days, signals=len(signals), next_minute_price_proxies=sum("next_minute_open" in e for e in evidence),
        available_history="UNKNOWN", briefs="UNKNOWN", execution_status="UNKNOWN",
        cost_model="v2-common-assumption", policy=POLICY["version"], accounts={})
    for account in ("A2", "B2"):
        market = CloseMarket(output / (account + ".sqlite3"), days)
        try:
            # No verified as-of daily bars, brief, or executable status in this
            # archive. Never invent them to make the engine buy.
            simulate(market, signals, [], [], {}, [], active=(account,))
            # These records describe a retrospective price lookup, not evidence
            # available to the policy at decision_at.
            audit_at = ts(datetime.now(TZ))
            for item in evidence:
                market.journal(account, audit_at, "test_proxy_evidence",
                               dict(item, audited_at=audit_at))
            market.db.commit()
            decisions = market.db.execute("SELECT count(*) FROM paper_decisions WHERE account=?", (account,)).fetchone()[0]
            fills = market.db.execute("SELECT count(*) FROM paper_results WHERE account=? AND status='SIMULATED_FILL'", (account,)).fetchone()[0]
            skips = market.db.execute("SELECT count(*) FROM paper_decisions WHERE account=? AND action='SKIP'", (account,)).fetchone()[0]
            summary["accounts"][account] = dict(decisions=decisions, skips=skips, proxy_fills=fills)
        finally:
            market.close()
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--archive", required=True)
    p.add_argument("--output", required=True, help="new private directory")
    a = p.parse_args()
    result = replay(a.archive, a.output)
    print(json.dumps({k: result[k] for k in ("source_mode", "days", "signals", "next_minute_price_proxies", "accounts")}))
