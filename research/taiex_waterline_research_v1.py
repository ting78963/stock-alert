# -*- coding: utf-8 -*-
"""Offline TAIEX moving-average regime and crossing research.

Input contract: taiex_daily_v1 JSON with date/close rows. This is a descriptive
research tool only; it does not choose an allocation or modify production code.
All risk figures are close-to-close because the source has closing prices only.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import hashlib
import json
import math
import statistics
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

try:
    from taiex_market_history_v1 import completed_week_closes, normalize_daily
except ImportError:  # Render can execute a downloaded copy from /tmp.
    import sys
    source_root = Path("/opt/render/project/src")
    if str(source_root) not in sys.path:
        sys.path.insert(0, str(source_root))
    from taiex_market_history_v1 import completed_week_closes, normalize_daily


DAILY_WINDOWS = (("D5", 5), ("D10", 10), ("D20", 20), ("D100", 100))
WEEKLY_WINDOW = 20
HORIZONS = (1, 3, 5, 10, 20)
MIN_GROUP_N = 30  # Reporting label only; never drops rows or groups.
STATE_NAMES = ("D5", "D10", "D20", "D100", "W20")


def load_history(path: Path):
    raw = path.read_bytes()
    obj = json.loads(raw.decode("utf-8"))
    if obj.get("schema") != "taiex_daily_v1" or not isinstance(obj.get("rows"), list):
        raise ValueError("Expected taiex_daily_v1 with a rows list")
    rows = normalize_daily(obj["rows"])
    if not rows:
        raise ValueError("No TAIEX daily rows")
    return rows, hashlib.sha256(raw).hexdigest(), obj.get("covered_through")


def _mean_tail(values, n):
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def _market_rows(rows):
    """Build as-of indicators. W20 only sees ISO weeks complete by close date."""
    closes = [float(r["close"]) for r in rows]
    dates = [date.fromisoformat(r["date"]) for r in rows]
    weekly = {}
    for row, d in zip(rows, dates):
        iso = d.isocalendar()
        # The latest observation in each ISO week is its completed weekly close.
        weekly[(iso.year, iso.week)] = float(row["close"])
    weekly_keys = sorted(weekly)
    weekly_fridays = [date.fromisocalendar(y, w, 5) for y, w in weekly_keys]
    weekly_closes = [weekly[key] for key in weekly_keys]
    daily_prefix = [0.0]
    for value in closes:
        daily_prefix.append(daily_prefix[-1] + value)
    weekly_prefix = [0.0]
    for value in weekly_closes:
        weekly_prefix.append(weekly_prefix[-1] + value)

    enriched = []
    for i, (row, d) in enumerate(zip(rows, dates)):
        cur = {"date": row["date"], "close": closes[i], "index": i}
        for name, width in DAILY_WINDOWS:
            cur[name] = ((daily_prefix[i + 1] - daily_prefix[i + 1 - width]) / width
                         if i + 1 >= width else None)
        # Exact equivalent of completed_week_closes(rows[:i+1], d+1): a week
        # only becomes eligible after its Friday has passed; Friday close is
        # usable for a Friday-after-close signal (as-of Saturday).
        complete_count = bisect.bisect_right(weekly_fridays, d)
        cur["W20"] = ((weekly_prefix[complete_count] - weekly_prefix[complete_count - WEEKLY_WINDOW])
                      / WEEKLY_WINDOW if complete_count >= WEEKLY_WINDOW else None)
        enriched.append(cur)
    return enriched


def _state(row, key):
    ma = row.get(key)
    if ma is None:
        return None
    close = row["close"]
    return 1 if close > ma else (-1 if close < ma else 0)


def _regime_key(row):
    states = [_state(row, k) for k in STATE_NAMES]
    if any(s is None or s == 0 for s in states):
        return None
    return "".join("1" if s > 0 else "0" for s in states)


def _summary(values):
    if not values:
        return {"n": 0, "up_rate_pct": None, "mean_return_pct": None,
                "median_return_pct": None, "mean_mae_pct": None,
                "mean_mfe_pct": None, "max_adverse_pct": None,
                "max_favorable_pct": None}
    return {
        "n": len(values),
        "up_rate_pct": 100 * sum(v["return_pct"] > 0 for v in values) / len(values),
        "mean_return_pct": statistics.fmean(v["return_pct"] for v in values),
        "median_return_pct": statistics.median(v["return_pct"] for v in values),
        "mean_mae_pct": statistics.fmean(v["mae_pct"] for v in values),
        "mean_mfe_pct": statistics.fmean(v["mfe_pct"] for v in values),
        "max_adverse_pct": min(v["mae_pct"] for v in values),
        "max_favorable_pct": max(v["mfe_pct"] for v in values),
    }


def _forward(rows, signal_i, horizon):
    """Close-only executable proxy: enter at next session close, then hold H."""
    entry_i = signal_i + 1
    exit_i = entry_i + horizon
    if exit_i >= len(rows):
        return None
    entry = rows[entry_i]["close"]
    path = [x["close"] for x in rows[entry_i : exit_i + 1]]
    exit_price = path[-1]
    returns = [(p / entry - 1) * 100 for p in path]
    return {"return_pct": (exit_price / entry - 1) * 100,
            "mae_pct": min(returns), "mfe_pct": max(returns),
            "entry_date": rows[entry_i]["date"], "exit_date": rows[exit_i]["date"]}


def _episodes(rows, keys):
    by_key = {k: [] for k in keys}
    active = None
    length = 0
    for row in rows:
        key = _regime_key(row)
        if key is None:
            if active is not None:
                by_key[active].append(length)
            active, length = None, 0
            continue
        if key == active:
            length += 1
        else:
            if active is not None:
                by_key[active].append(length)
            active, length = key, 1
    if active is not None:
        by_key[active].append(length)
    return by_key


def _regime_analysis(rows):
    keys = [format(i, "05b") for i in range(32)]
    eligible = [(i, _regime_key(row)) for i, row in enumerate(rows)]
    eligible = [(i, k) for i, k in eligible if k is not None]
    counts = Counter(k for _, k in eligible)
    episodes = _episodes(rows, keys)
    combos, horizon_rows = [], []
    denominator = len(eligible)
    for key in keys:
        lens = episodes[key]
        combos.append({
            "bits_D5_D10_D20_D100_W20": key,
            "above": ",".join(name for name, bit in zip(STATE_NAMES, key) if bit == "1"),
            "below": ",".join(name for name, bit in zip(STATE_NAMES, key) if bit == "0"),
            "observations": counts[key],
            "share_of_eligible_pct": 100 * counts[key] / denominator if denominator else None,
            "episode_count": len(lens),
            "episode_mean_sessions": statistics.fmean(lens) if lens else None,
            "episode_median_sessions": statistics.median(lens) if lens else None,
            "episode_max_sessions": max(lens) if lens else None,
            "sample_label": "LOW_N" if counts[key] < MIN_GROUP_N else "DESCRIPTIVE",
        })
        indices = [i for i, k in eligible if k == key]
        for h in HORIZONS:
            values = [v for i in indices if (v := _forward(rows, i, h)) is not None]
            s = _summary(values)
            horizon_rows.append({"regime": key, "horizon_sessions": h,
                                 "eligible_regime_n": len(indices),
                                 "right_censored_n": len(indices) - s["n"], **s,
                                 "sample_label": "LOW_N" if s["n"] < MIN_GROUP_N else "DESCRIPTIVE"})
    return combos, horizon_rows, denominator, len(rows) - denominator


def _cross_status(rows, key, i, direction):
    s = _state(rows[i], key)
    return s == (1 if direction == "UP" else -1)


def _cross_events(rows):
    events, summaries = [], []
    ma_keys = [n for n, _ in DAILY_WINDOWS] + ["W20"]
    for key in ma_keys:
        for direction in ("UP", "DOWN"):
            target = 1 if direction == "UP" else -1
            opposite = -target
            crossing_indices = []
            for i in range(1, len(rows)):
                prev, cur = _state(rows[i - 1], key), _state(rows[i], key)
                if prev is None or cur is None:
                    continue
                if (prev <= 0 and cur > 0) if direction == "UP" else (prev >= 0 and cur < 0):
                    crossing_indices.append(i)
            for cross_i in crossing_indices:
                for confirm_n in (1, 2, 3):
                    confirm_i = cross_i + confirm_n - 1
                    available = confirm_i < len(rows)
                    confirmed = available and all(_state(rows[j], key) == target
                                                  for j in range(cross_i, confirm_i + 1))
                    if not available:
                        outcome = "CENSORED_CONFIRMATION"
                    elif confirmed:
                        outcome = "CONFIRMED"
                    else:
                        outcome = "FAILED_CONFIRMATION"
                    missed = ((rows[confirm_i]["close"] / rows[cross_i]["close"] - 1) * 100
                              if confirmed and confirm_n > 1 else (0.0 if confirmed else None))
                    false_rows = {}
                    if confirmed:
                        for window in (5, 10):
                            end = confirm_i + window
                            if end >= len(rows):
                                false_rows[f"false_{window}d"] = None
                                false_rows[f"false_{window}d_complete"] = False
                            else:
                                failed = any(
                                    (_state(rows[j], key) == opposite or _state(rows[j], key) == 0)
                                    for j in range(confirm_i + 1, end + 1)
                                )
                                false_rows[f"false_{window}d"] = failed
                                false_rows[f"false_{window}d_complete"] = True
                    else:
                        false_rows = {"false_5d": None, "false_5d_complete": False,
                                      "false_10d": None, "false_10d_complete": False}
                    event = {"ma": key, "direction": direction, "confirm_closes": confirm_n,
                             "cross_date": rows[cross_i]["date"],
                             "cross_close": rows[cross_i]["close"], "outcome": outcome,
                             "confirmation_date": rows[confirm_i]["date"] if confirmed else None,
                             "confirmation_close": rows[confirm_i]["close"] if confirmed else None,
                             "missed_move_cross_to_confirm_pct": missed, **false_rows}
                    for h in HORIZONS:
                        fwd = _forward(rows, confirm_i, h) if confirmed else None
                        event[f"return_{h}d_pct"] = fwd["return_pct"] if fwd else None
                        event[f"mae_{h}d_close_pct"] = fwd["mae_pct"] if fwd else None
                        event[f"mfe_{h}d_close_pct"] = fwd["mfe_pct"] if fwd else None
                    events.append(event)

            for confirm_n in (1, 2, 3):
                subset = [e for e in events if e["ma"] == key and e["direction"] == direction
                          and e["confirm_closes"] == confirm_n]
                complete = [e for e in subset if e["outcome"] != "CENSORED_CONFIRMATION"]
                confirmed = [e for e in complete if e["outcome"] == "CONFIRMED"]
                summary = {"ma": key, "direction": direction, "confirm_closes": confirm_n,
                           "cross_events": len(subset), "confirmation_window_complete_n": len(complete),
                           "confirmed_n": len(confirmed),
                           "failed_confirmation_n": sum(e["outcome"] == "FAILED_CONFIRMATION" for e in complete),
                           "confirmation_failure_rate_pct":
                               100 * sum(e["outcome"] == "FAILED_CONFIRMATION" for e in complete) / len(complete)
                               if complete else None,
                           "mean_missed_move_pct": statistics.fmean(e["missed_move_cross_to_confirm_pct"]
                                                                      for e in confirmed) if confirmed else None,
                           "sample_label": "LOW_N" if len(confirmed) < MIN_GROUP_N else "DESCRIPTIVE"}
                for window in (5, 10):
                    measured = [e for e in confirmed if e[f"false_{window}d_complete"]]
                    summary[f"false_{window}d_n"] = sum(bool(e[f"false_{window}d"]) for e in measured)
                    summary[f"false_{window}d_denominator"] = len(measured)
                    summary[f"false_{window}d_rate_pct"] = (
                        100 * summary[f"false_{window}d_n"] / len(measured) if measured else None)
                for h in HORIZONS:
                    vals = [e[f"return_{h}d_pct"] for e in confirmed if e[f"return_{h}d_pct"] is not None]
                    summary[f"return_{h}d_n"] = len(vals)
                    summary[f"return_{h}d_up_rate_pct"] = 100 * sum(v > 0 for v in vals) / len(vals) if vals else None
                    summary[f"return_{h}d_mean_pct"] = statistics.fmean(vals) if vals else None
                    summary[f"return_{h}d_median_pct"] = statistics.median(vals) if vals else None
                    maes = [e[f"mae_{h}d_close_pct"] for e in confirmed if e[f"mae_{h}d_close_pct"] is not None]
                    mfes = [e[f"mfe_{h}d_close_pct"] for e in confirmed if e[f"mfe_{h}d_close_pct"] is not None]
                    summary[f"return_{h}d_mean_mae_close_pct"] = statistics.fmean(maes) if maes else None
                    summary[f"return_{h}d_mean_mfe_close_pct"] = statistics.fmean(mfes) if mfes else None
                summaries.append(summary)
    return events, summaries


def _write_csv(path, rows):
    rows = list(rows)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    fields = list(dict.fromkeys(k for row in rows for k in row))
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def run(input_path, output_dir):
    input_path, output_dir = Path(input_path), Path(output_dir)
    rows, digest, covered = load_history(input_path)
    enriched = _market_rows(rows)
    combos, regime_horizons, eligible_n, excluded_n = _regime_analysis(enriched)
    crossing_events, crossing_summary = _cross_events(enriched)
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(output_dir / "regime_combinations.csv", combos)
    _write_csv(output_dir / "regime_horizons.csv", regime_horizons)
    _write_csv(output_dir / "crossing_events.csv", crossing_events)
    _write_csv(output_dir / "crossing_summary.csv", crossing_summary)
    metadata = {
        "research": "taiex_waterline_v1", "input_schema": "taiex_daily_v1",
        "input_sha256": digest, "covered_through": covered,
        "row_count": len(rows), "date_start": rows[0]["date"], "date_end": rows[-1]["date"],
        "eligible_regime_observations": eligible_n, "excluded_insufficient_or_equal_ma": excluded_n,
        "regime_combinations_emitted": len(combos), "crossing_events_emitted": len(crossing_events),
        "entry_proxy": "next available market session CLOSE after signal close; close-only proxy, not next open",
        "risk_basis": "close-to-close only; no intraday high/low available",
        "weekly_asof": "repository completed_week_closes(daily, signal_date + 1 calendar day)",
        "censoring": "incomplete forward horizons/confirmation windows excluded from rates, never failures",
        "small_sample_threshold": MIN_GROUP_N,
        "not_a_recommendation": True,
    }
    (output_dir / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "TAIEX waterline v1 — descriptive research only",
        f"Rows: {len(rows)}; dates: {rows[0]['date']}..{rows[-1]['date']}; input SHA256: {digest}",
        f"Eligible 32-regime observations: {eligible_n}; insufficient/equal-MA excluded: {excluded_n}",
        f"Regime combinations: {len(combos)} (including zero-count states); crossing event rows: {len(crossing_events)}",
        "Returns use next-session close as a close-only entry proxy; risk is close-based, not intraday drawdown.",
        "Weekly MA20 uses only weeks returned by completed_week_closes as of signal date + 1 day.",
        "Incomplete horizons are right-censored and excluded, not treated as losses.",
        f"Groups below {MIN_GROUP_N} observations are labeled LOW_N; no allocation or confirmation rule is selected.",
        "See CSV files for the complete tables.",
    ]
    (output_dir / "REPORT.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default="/var/data/stock-alert/market_data/taiex_daily.json")
    parser.add_argument("--output", default="/tmp/taiex_waterline_v1")
    args = parser.parse_args()
    print(json.dumps(run(args.input, args.output), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

