# -*- coding: utf-8 -*-
"""Deterministic, close-confirmed TAIEX allocation waterline state.

The state is replayed from the existing read-only daily TAIEX store. No new
database, scheduler, API call, thread, or persistent state is introduced.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from datetime import date, timedelta
from pathlib import Path

from taiex_market_history_v1 import completed_week_closes, normalize_daily

LEVELS = (20, 30, 50, 70, 80)
SHORT_LINES = (5, 10, 20)
LONG_LINES = (100, "week20")
ALL_LINES = (5, 10, 20, 100, "week20")
MIN_DAILY = (5, 10, 20, 100)


def _line_sort(lines):
    return sorted(lines, key=ALL_LINES.index)


def baseline_target(above):
    """Lookup the user's 3x4 table with long-term risk priority."""
    if any(type(above.get(k)) is not bool for k in ALL_LINES):
        raise ValueError("complete boolean MA states required")
    if not above[100] or not above["week20"]:
        row = (30, 20, 20, 20)
    elif not above[20]:
        row = (50, 30, 30, 30)
    else:
        row = (80, 70, 50, 50)
    if above[5] and above[10]:
        col = 0
    elif above[10]:
        col = 1
    elif above[5]:
        col = 2
    else:
        col = 3
    return row[col]


def _target_observation(row):
    """Derive strict side states; equality is neutral and cannot confirm."""
    close = float(row["close"])
    ma = row["ma"]
    if not math.isfinite(close) or close <= 0:
        raise ValueError("invalid close")
    raw = {}
    for line in ALL_LINES:
        value = ma.get(line)
        if value is None or not math.isfinite(float(value)) or float(value) <= 0:
            return None
        value = float(value)
        raw[line] = 1 if close > value else -1 if close < value else 0
    return {"date": str(row["date"])[:10], "close": close, "ma": {k: float(ma[k]) for k in ALL_LINES},
            "raw": raw}


def _display_fields(close, ma, above, touching):
    caps = {}
    if not above[20]:
        caps[20] = 50
    if not above[100]:
        caps[100] = 30
    if not above["week20"]:
        caps["week20"] = 30
    bias = {k: (close / ma[k] - 1) * 100 for k in ALL_LINES}
    return {"above": dict(above), "ma": dict(ma), "touching": list(touching),
            "caps": caps, "bias": bias}


def _apply_one(observations, include_history=True):
    """Replay state; observations contain date, close and ma:{5,10,20,100,'week20'}."""
    history = [] if include_history else None
    latest = None
    initial_date = None
    target = None
    effective = None
    pending_down = {}  # line -> valid strict-below close count
    pending_up = None  # {lines: set, count, required}
    long_restricted = False
    long_recovery_days = 0
    pending_long_release = False
    previous_date = None

    def record(item):
        nonlocal latest
        latest = item
        if history is not None:
            history.append(item)

    for source in observations:
        obs = _target_observation(source)
        day = str(source.get("date", ""))[:10]
        if obs is None:
            # Unknown input does not produce an adjustment and invalidates streak proof.
            pending_down.clear()
            pending_up = None
            long_recovery_days = 0
            record({"date": day, "status": "pending", "target": target,
                            "cash": 100 - target if target is not None else None,
                            "delta": 0, "action": "資料不足，維持原水位", "reason": "MA資料不足"})
            previous_date = day
            continue

        # Do not count the same completed trading date more than once.
        if previous_date == obs["date"]:
            continue
        if previous_date is not None and obs["date"] < previous_date:
            raise ValueError("observations must be ordered by date")
        previous_date = obs["date"]
        raw = obs["raw"]
        touching = [k for k, side in raw.items() if side == 0]

        if effective is None:
            if touching:
                record({"date": obs["date"], "status": "pending", "target": None, "cash": None,
                        "delta": 0, "action": "資料不足，維持原水位",
                        "reason": "首次初始化時收盤等於均線，缺少原有方向狀態",
                        "ma": dict(obs["ma"]), "touching": touching})
                continue
            effective = {k: raw[k] > 0 for k in ALL_LINES}
            target = baseline_target(effective)
            initial_date = obs["date"]
            record({"date": obs["date"], "status": "ok", "target": target,
                            "cash": 100 - target, "delta": 0, "action": "初始基準", "reason": "首個有效日以基準表初始化",
                            **_display_fields(obs["close"], obs["ma"], effective, touching),
                            "raw_target": target, "events": {},
                            "long_restricted": not effective[100] or not effective["week20"]})
            long_restricted = not effective[100] or not effective["week20"]
            continue

        before = target
        prev_effective = dict(effective)
        # Equality keeps the previous state; it neither crosses nor confirms a day.
        for line in ALL_LINES:
            if raw[line] != 0:
                effective[line] = raw[line] > 0

        down_crosses = {k for k in ALL_LINES if prev_effective[k] and raw[k] < 0}
        up_crosses = {k for k in ALL_LINES if not prev_effective[k] and raw[k] > 0}
        strict_below = {k for k in ALL_LINES if raw[k] < 0}
        strict_above_long = all(raw[k] > 0 for k in LONG_LINES)
        desired = baseline_target(effective)
        reasons = []
        adjusted_lines = []
        long_release_today = False

        # Resolve pending single-line reductions, cancelling only after recovery.
        for line in list(pending_down):
            if raw[line] > 0:
                del pending_down[line]
            elif raw[line] < 0:
                pending_down[line] += 1
            # A touch freezes, but does not increment, the confirmation count.
        newly_added_down = down_crosses - set(pending_down)
        for line in newly_added_down:
            pending_down[line] = 1

        # An added breakdown while any single-line breakdown is pending is immediate.
        old_pending_plus_new = bool(down_crosses) and any(
            line in pending_down and line not in down_crosses for line in pending_down
        )
        short_multi_down = len(down_crosses.intersection(SHORT_LINES)) >= 2
        long_break = any(not effective[line] for line in LONG_LINES)
        if long_break:
            long_restricted = True
            long_recovery_days = 0
            pending_long_release = False
            if target > 30:
                target = 30
                reasons.append("日100MA或週20MA跌破，立即限制30%")
                adjusted_lines.extend(k for k in LONG_LINES if k in down_crosses)
        elif long_restricted:
            if strict_above_long:
                long_recovery_days += 1
            elif any(raw[k] < 0 for k in LONG_LINES):
                long_recovery_days = 0
            # Touches freeze the long recovery counter.
            if long_recovery_days >= 3:
                long_restricted = False
                long_release_today = True
                reasons.append("日100MA及週20MA連續3個有效交易日站穩")

        # A short-line break on the release date has priority over an increase.
        # Keep the long-cap release pending until the short-line confirmation is
        # resolved, then rebase to the now-unrestricted baseline instead of
        # leaving the target permanently at the old 30% cap.
        if long_release_today and (
                down_crosses.intersection(SHORT_LINES)
                or set(pending_down).intersection(SHORT_LINES)):
            pending_long_release = True

        immediate_down = short_multi_down or old_pending_plus_new
        confirmed_down = {k for k, count in pending_down.items() if count >= 2}
        if immediate_down:
            if desired < target:
                target = desired
                reasons.append("短中期新增多線跌破，立即減碼")
                adjusted_lines.extend(_line_sort(down_crosses.intersection(SHORT_LINES)))
            # The immediate action consumes currently broken short-line events.
            for line in list(pending_down):
                if line in strict_below:
                    del pending_down[line]
        elif confirmed_down:
            if desired < target:
                target = desired
                reasons.append("單線連續2個有效交易日未站回")
                adjusted_lines.extend(_line_sort(confirmed_down))
            for line in confirmed_down:
                pending_down.pop(line, None)

        if long_restricted and target > 30:
            target = 30

        # Upward confirmation rules. Any new down-cross has risk priority and
        # cancels the current add confirmation. D5 alone never initiates an add.
        if down_crosses:
            pending_up = None
        else:
            required = None
            qualifying = set()
            up_short = up_crosses.intersection(SHORT_LINES)
            up_long = up_crosses.intersection(LONG_LINES)
            if up_long:
                qualifying |= up_long
                required = 3
            if len(up_short) >= 2:
                qualifying |= up_short
                required = max(required or 0, 2)
            elif len(up_short) == 1:
                line = next(iter(up_short))
                if line == 10:
                    qualifying.add(line)
                    required = max(required or 0, 2)
                elif line == 20:
                    qualifying.add(line)
                    required = max(required or 0, 3)
                # A lone D5 recovery has no add qualification.
            if qualifying:
                if pending_up is None:
                    pending_up = {"lines": set(qualifying), "count": 1, "required": required}
                else:
                    pending_up["lines"].update(qualifying)
                    pending_up["count"] = 1
                    pending_up["required"] = max(pending_up["required"], required)
            elif pending_up is not None:
                if any(raw[k] < 0 for k in pending_up["lines"]):
                    pending_up = None
                elif not any(raw[k] == 0 for k in pending_up["lines"]):
                    pending_up["count"] += 1
                # Touches freeze count without confirming another day.

            # Long-term cap can only be removed by both long lines' own 3-day proof.
            if pending_up is not None and pending_up["count"] >= pending_up["required"]:
                needs_long_release = any(k in LONG_LINES for k in pending_up["lines"]) or long_release_today
                long_gate = (not long_restricted and strict_above_long) if needs_long_release else True
                proposed = min(desired, 30) if long_restricted else desired
                if long_gate and proposed > target:
                    target = proposed
                    reasons.append("均線站回達成加碼確認")
                    adjusted_lines.extend(_line_sort(pending_up["lines"]))
                pending_up = None
        # A completed long recovery may restore the baseline only when no
        # shorter-line add is still awaiting its own confirmation.
        if long_release_today and pending_up is None and not down_crosses and desired > target:
            target = desired
            reasons.append("長期風控解除，回到當日基準水位")
            adjusted_lines.extend(LONG_LINES)
        if (pending_long_release and not long_restricted and not down_crosses
                and not pending_down and pending_up is None):
            if target != desired:
                target = desired
                reasons.append("長期風控解除後，短線事件確認完成，恢復基準水位")
            pending_long_release = False
        if long_restricted:
            target = min(target, 30)

        delta = target - before
        action = "評估增碼" if delta > 0 else "評估減碼、回收現金" if delta < 0 else "維持"
        event_map = {k: ("突破" if raw[k] > 0 else "跌破") for k in adjusted_lines if raw[k] != 0}
        record({"date": obs["date"], "status": "ok", "target": target,
                        "cash": 100 - target, "delta": delta, "action": action,
                        "reason": "；".join(dict.fromkeys(reasons)) if reasons else "未達確認條件，維持原水位",
                        "events": event_map,
                        **_display_fields(obs["close"], obs["ma"], effective, touching),
                        "raw_target": desired, "long_restricted": long_restricted,
                        "pending_down": _line_sort(pending_down),
                        "pending_up": _line_sort(pending_up["lines"]) if pending_up else [],
                        "long_recovery_days": long_recovery_days})

    if latest is None or target is None:
        result = {"status": "pending", "target": None, "cash": None, "delta": 0,
                  "action": "資料不足，維持原水位", "reason": "有效日線或均線不足",
                  "initial_date": None}
    else:
        result = {**latest, "initial_date": initial_date}
    if include_history:
        result["history"] = history
    return result


def replay_waterline(rows, as_of, include_history=False):
    """Pure replay from completed daily closes before as_of; no state writes."""
    cutoff = str(as_of)[:10]
    daily = [r for r in normalize_daily(rows) if r["date"] < cutoff]
    closes = [float(r["close"]) for r in daily]
    def iter_observations():
        for i, row in enumerate(daily):
            if i + 1 < 100:
                continue
            d = date.fromisoformat(row["date"])
            ma = {n: sum(closes[i + 1 - n : i + 1]) / n for n in MIN_DAILY}
            completed = completed_week_closes(daily[: i + 1], d + timedelta(days=1))
            weekly_closes = [float(x["close"]) for x in completed]
            week20 = sum(weekly_closes[-20:]) / 20 if len(weekly_closes) >= 20 else None
            if week20 is None:
                continue
            yield {"date": row["date"], "close": row["close"],
                   "ma": {**ma, "week20": week20}}
    return _apply_one(iter_observations(), include_history=include_history)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="/var/data/stock-alert/market_data/taiex_daily.json")
    parser.add_argument("--as-of", default=date.today().isoformat())
    parser.add_argument("--recent", type=int, default=20)
    args = parser.parse_args()
    path = Path(args.input)
    raw = path.read_bytes()
    obj = json.loads(raw.decode("utf-8"))
    if obj.get("schema") != "taiex_daily_v1":
        raise SystemExit("STOP: TAIEX history schema mismatch")
    result = replay_waterline(obj["rows"], args.as_of, include_history=True)
    result["recent"] = result.get("history", [])[-max(0, args.recent):]
    result.pop("history", None)
    result["input_date_range"] = [
        min((r["date"] for r in obj["rows"]), default=None),
        max((r["date"] for r in obj["rows"] if r["date"] < args.as_of), default=None),
    ]
    result["input_sha256"] = hashlib.sha256(raw).hexdigest()
    result["covered_through"] = obj.get("covered_through")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
