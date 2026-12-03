"""Exploratory F15 analysis: rapid-upside features and market upside potential.

Reads the preserved 20261203T135612Z research tables, F15 trajectories, the
existing SQLite daily_ohlcv table in read-only mode, and the original market
labels. It does not fetch data, simulate exits, or infer an executable target.
All outcomes stop at the fixed 2026-12-02 cutoff.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import runpy
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from statistics import mean, median

DEFAULT_ROOT = Path("/var/data/stock-alert")
DEFAULT_RUN = DEFAULT_ROOT / "research" / "quality_exploratory_v1" / "20261203T135612Z"
DEFAULT_CUTOFF = "2026-12-02"
EXPECTED_COUNTS = {"all_valid": 609, "indicator_rows": 609,
                   "indicator_evaluated": 601, "mature_d5": 518}
EXPECTED_QUALITY = {"PURE_FOUR": 166, "SIX": 4, "NOT_FOUR": 344, "UNKNOWN": 4}
MIN_COMBINATION_N = 30
MIN_LIFT = 1.20
MAX_COMBINATIONS = 10
REGIMES = ("BULL", "WEAK", "BEAR", "SIDEWAYS", "UNKNOWN")
QUALITY_GROUPS = ("ALL", "P1", "A", "B", "C", "NOT_FOUR", "PURE_FOUR", "SIX", "UNKNOWN")
HORIZONS = (3, 5, 10, 15)
OPTIONAL_INPUTS = {"quality_summary"}


def _num(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _identity(row):
    key = (str(row.get("date", ""))[:10], str(row.get("stock_id", "")).zfill(4),
           str(row.get("signal_type", row.get("signal_class", ""))).upper(),
           str(row.get("recognition_time", ""))[:5])
    return key if all(key) else None


def _record_identity(record):
    ident = record.get("identity") or {}
    key = (str(ident.get("date", ""))[:10], str(ident.get("stock_id", "")).zfill(4),
           str(ident.get("signal_class", "")).upper(),
           str(ident.get("recognition_time", ""))[:5])
    return key if all(key) else None


def _read_csv(path):
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    keys = [_identity(row) for row in rows]
    if any(key is None for key in keys) or len(keys) != len(set(keys)):
        raise RuntimeError(f"INVALID_OR_DUPLICATE_IDENTITY:{path}")
    return rows


def _write_csv(path, rows, fieldnames=None):
    path = Path(path)
    rows = list(rows)
    fields = list(fieldnames or dict.fromkeys(k for row in rows for k in row))
    if not fields:
        fields = ["status", "reason"]
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        if fields:
            writer.writeheader()
            writer.writerows(rows)


def _market_bucket(value):
    """Preserve the original label and map the documented weak regime explicitly."""
    text = str(value or "").strip()
    aliases = {
        "BULL": "BULL", "BULLISH": "BULL", "多頭": "BULL", "偏多": "BULL", "多方": "BULL",
        "WEAK": "WEAK", "WEAKNESS": "WEAK", "弱勢": "WEAK", "偏弱": "WEAK",
        "BEAR": "BEAR", "BEARISH": "BEAR", "空頭": "BEAR", "偏空": "BEAR", "空方": "BEAR",
        "SIDEWAYS": "SIDEWAYS", "NEUTRAL": "SIDEWAYS", "盤整": "SIDEWAYS", "中性": "SIDEWAYS",
    }
    return aliases.get(text.upper(), aliases.get(text, "UNKNOWN"))


def _previous_market_bucket(value):
    """Exact alias set from quality_profit_target_research_v1 before WEAK support."""
    text = str(value or "").strip()
    aliases = {
        "BULL": "BULL", "BULLISH": "BULL", "多頭": "BULL", "偏多": "BULL",
        "BEAR": "BEAR", "BEARISH": "BEAR", "空頭": "BEAR", "偏空": "BEAR",
        "SIDEWAYS": "SIDEWAYS", "NEUTRAL": "SIDEWAYS", "盤整": "SIDEWAYS", "中性": "SIDEWAYS",
    }
    return aliases.get(text.upper(), aliases.get(text, "UNKNOWN"))


def _load_original_market_labels(raw_json, source_py, helper_path=None):
    """Load the established pairing helper from its own research module."""
    helper_path = Path(helper_path) if helper_path else Path(__file__).with_name("quality_profit_target_research_v1.py")
    return _load_market_labels_with_helper(raw_json, source_py, helper_path)


def _load_market_labels_with_helper(raw_json, source_py, helper_path):
    namespace = runpy.run_path(str(helper_path), run_name="_rapid_upside_market_helper")
    helper = namespace.get("_original_market_labels")
    if not callable(helper):
        raise RuntimeError("ORIGINAL_MARKET_PAIRING_HELPER_MISSING")
    return helper(raw_json, source_py)


def _input_paths(root, run_dir, market_helper):
    root, run_dir = Path(root), Path(run_dir)
    return {
        "all_valid": run_dir / "01_signals" / "all_valid_signals.csv",
        "indicators": run_dir / "02_indicators" / "indicator_rebuild.csv",
        "mature_d5": run_dir / "03_mature" / "mature_d5_signals.csv",
        "quality": run_dir / "04_quality" / "quality_advantage_mature_d5_signals.csv",
        "quality_summary": run_dir / "04_quality" / "quality_advantage_mature_d5_summary.json",
        "f15": root / "f15_eod" / "trajectory_v1",
        "db": root / "shared_history_stage_v1.sqlite3",
        "calendar": root / "market_data" / "taiex_daily.json",
        "market_json": root / "research" / "quality_v1" / "b_signal_research_v1.json",
        "market_py": root / "research" / "quality_v1" / "class_research_v2.py",
        "market_helper": Path(market_helper),
    }


def _missing_required_inputs(paths):
    return [f"{name}:{path}" for name, path in paths.items()
            if name not in OPTIONAL_INPUTS and not path.exists()]


def _validate_cohort(all_rows, indicator_rows, mature_rows, quality_rows,
                     cutoff=DEFAULT_CUTOFF):
    if len(all_rows) != EXPECTED_COUNTS["all_valid"]:
        raise RuntimeError(f"ALL_VALID_COUNT:{len(all_rows)}!={EXPECTED_COUNTS['all_valid']}")
    if len(indicator_rows) != EXPECTED_COUNTS["indicator_rows"]:
        raise RuntimeError(f"INDICATOR_ROW_COUNT:{len(indicator_rows)}!={EXPECTED_COUNTS['indicator_rows']}")
    evaluated = sum(str(r.get("rebuild_status", "")).upper() == "EVALUATED" for r in indicator_rows)
    if evaluated != EXPECTED_COUNTS["indicator_evaluated"]:
        raise RuntimeError(f"INDICATOR_EVALUATED_COUNT:{evaluated}!={EXPECTED_COUNTS['indicator_evaluated']}")
    if len(mature_rows) != EXPECTED_COUNTS["mature_d5"] or len(quality_rows) != EXPECTED_COUNTS["mature_d5"]:
        raise RuntimeError("MATURE_D5_OR_QUALITY_COUNT_MISMATCH")
    quality_counts = Counter(str(r.get("quality_group") or "UNKNOWN").upper() for r in quality_rows)
    actual_quality = {k: quality_counts.get(k, 0) for k in EXPECTED_QUALITY}
    if actual_quality != EXPECTED_QUALITY:
        raise RuntimeError(f"QUALITY_GROUP_COUNTS:{actual_quality}!={EXPECTED_QUALITY}")
    all_keys = {_identity(r) for r in all_rows}
    indicator_keys = {_identity(r) for r in indicator_rows}
    mature_keys = {_identity(r) for r in mature_rows}
    quality_keys = {_identity(r) for r in quality_rows}
    if indicator_keys != all_keys:
        raise RuntimeError("INDICATOR_IDENTITY_SET_MISMATCH")
    if not mature_keys.issubset(all_keys) or quality_keys != mature_keys:
        raise RuntimeError("MATURE_QUALITY_IDENTITY_SET_MISMATCH")
    signal_days = [key[0] for key in all_keys]
    if min(signal_days) != "2026-09-29" or max(signal_days) != cutoff:
        raise RuntimeError(f"SIGNAL_DATE_RANGE:{min(signal_days)}..{max(signal_days)}; expected 2026-09-29..{cutoff}")
    if any(day > cutoff for day in signal_days):
        raise RuntimeError("INPUT_CONTAINS_SIGNAL_AFTER_FIXED_CUTOFF")
    return evaluated, actual_quality


def _market_audit(signals, labels):
    raw_counts = Counter()
    mapped_counts = Counter()
    reasons = Counter()
    previous_counts = Counter()
    previous_unknown_reasons = Counter()
    assigned = {}
    for row in signals:
        key = _identity(row)
        market_key = key[:3]
        if market_key not in labels:
            raw, bucket, reason = "", "UNKNOWN", "NO_ORIGINAL_RESEARCH_PAIR"
            previous_bucket = "UNKNOWN"
            previous_unknown_reasons[reason] += 1
        else:
            raw = str(labels[market_key]).strip()
            bucket = _market_bucket(raw)
            reason = "" if bucket != "UNKNOWN" else "UNRECOGNIZED_ORIGINAL_LABEL"
            previous_bucket = _previous_market_bucket(raw)
            if previous_bucket == "UNKNOWN":
                previous_unknown_reasons["ORIGINAL_LABEL_UNMAPPED_BY_PREVIOUS_BUCKET"] += 1
        assigned[key] = (raw, bucket, reason)
        raw_counts[raw or "<NO_PAIR>"] += 1
        mapped_counts[bucket] += 1
        previous_counts[previous_bucket] += 1
        if reason:
            reasons[reason] += 1
    audit = [{"original_market_label": raw, "mapped_regime": _market_bucket(raw), "n_signals": n}
             for raw, n in sorted(raw_counts.items())]
    legacy_unknown = [{"date": _identity(r)[0], "stock_id": _identity(r)[1],
                       "signal_class": _identity(r)[2],
                       "raw_label": assigned[_identity(r)][0],
                       "current_bucket": assigned[_identity(r)][1],
                       "reason": assigned[_identity(r)][2] or "PREVIOUS_ALIAS_DID_NOT_INCLUDE_LABEL"}
                      for r in signals
                      if _previous_market_bucket(assigned[_identity(r)][0]) == "UNKNOWN"]
    return (assigned, audit, dict(reasons), dict(mapped_counts),
            dict(previous_counts), dict(previous_unknown_reasons), legacy_unknown)


def _gain_bucket(value):
    x = _num(value)
    if x is None:
        return "UNKNOWN"
    if x < 0:
        return "NEGATIVE"
    if x >= 9:
        return "9%+"
    low = int(math.floor(x))
    return f"{low}-{low + 1}%"


def _time_bucket(value):
    text = str(value or "")[:5]
    try:
        hour, minute = map(int, text.split(":"))
    except (ValueError, TypeError):
        return "UNKNOWN"
    if hour < 9 or (hour == 9 and minute < 0) or hour > 13 or (hour == 13 and minute > 30):
        return "OUT_OF_SESSION"
    return f"{hour:02d}:00-{hour:02d}:59" if hour < 13 else "13:00-13:30"


def _pressure_group(row):
    for period in (100, 20, 10, 5):
        position = str(row.get(f"price_vs_ma{period}") or "UNKNOWN").upper()
        if position == "UNKNOWN":
            return "UNKNOWN"
        if position != "ABOVE":
            return f"{period}MA_PRESSURE"
    return "NO_MA_PRESSURE"


def _feature_values(row, quality, market):
    return {
        "signal_class": str(row.get("signal_type") or "UNKNOWN").upper(),
        "price_vs_ma5": str(row.get("price_vs_ma5") or "UNKNOWN").upper(),
        "price_vs_ma10": str(row.get("price_vs_ma10") or "UNKNOWN").upper(),
        "price_vs_ma20": str(row.get("price_vs_ma20") or "UNKNOWN").upper(),
        "price_vs_ma100": str(row.get("price_vs_ma100") or "UNKNOWN").upper(),
        "ma_pressure": _pressure_group(row),
        "osc_sign": str(row.get("osc_sign") or "UNKNOWN").upper(),
        "osc_trend": str(row.get("osc_trend") or "UNKNOWN").upper(),
        "weekly_kd": str(row.get("weekly_kd") or "UNKNOWN"),
        "ma_cross_day": str(row.get("ma_cross_day_1_5") or "UNKNOWN").upper(),
        "recognition_time": _time_bucket(row.get("recognition_time")),
        "recognition_gain": _gain_bucket(row.get("recognition_gain_pct")),
        "quality_group": quality,
        "market_regime": market,
    }


FEATURE_FIELDS = (
    "signal_class", "price_vs_ma5", "price_vs_ma10", "price_vs_ma20", "price_vs_ma100",
    "ma_pressure", "osc_sign", "osc_trend", "weekly_kd", "ma_cross_day",
    "recognition_time", "recognition_gain", "quality_group", "market_regime",
)


def _outcome_status(row, prefix):
    return str(row.get(f"{prefix}_status") or "UNKNOWN").upper()


def _outcome_adverse(row, prefix, status):
    if prefix == "near_limit_2day_proxy":
        return _num(row.get("near_limit_2day_proxy_max_adverse_before_proxy_pct"))
    if status == "HIT":
        value = _num(row.get(f"{prefix}_max_adverse_before_hit_pct"))
        return value
    return _num(row.get(f"{prefix}_max_adverse_window_pct"))


def _outcome_days(row, prefix):
    return _num(row.get(f"{prefix}_days_after_signal"))


def _feature_statistics(records, target, label, min_n=1):
    complete = [r for r in records if r["status"] in {"HIT", "NOT_HIT"}]
    hits = [r for r in complete if r["status"] == "HIT"]
    baseline = len(hits) / len(complete) if complete else None
    output = []
    for field in FEATURE_FIELDS:
        categories = sorted({r["features"].get(field, "UNKNOWN") or "UNKNOWN" for r in complete})
        for category in categories:
            group = [r for r in complete if (r["features"].get(field) or "UNKNOWN") == category]
            good = [r for r in group if r["status"] == "HIT"]
            bad = [r for r in group if r["status"] == "NOT_HIT"]
            adverse = [r["adverse_pct"] for r in group if r["adverse_pct"] is not None]
            hit_days = [r["hit_days"] for r in good if r["hit_days"] is not None]
            rate = len(good) / len(group) if group else None
            output.append({
                "target": target, "target_label": label, "feature": field, "category": category,
                "complete_n": len(complete), "success_n": len(hits), "not_success_n": len(complete) - len(hits),
                "feature_n": len(group), "feature_success_n": len(good), "feature_not_success_n": len(bad),
                "feature_pct_of_success_group": len(good) / len(hits) if hits else None,
                "feature_pct_of_not_success_group": len(bad) / (len(complete) - len(hits)) if len(complete) > len(hits) else None,
                "feature_success_rate": rate, "baseline_success_rate": baseline,
                "relative_lift": rate / baseline if rate is not None and baseline else None,
                "small_sample_flag": len(group) < MIN_COMBINATION_N,
                "max_adverse_mean_pct": mean(adverse) if adverse else None,
                "max_adverse_median_pct": median(adverse) if adverse else None,
                "hit_days_mean": mean(hit_days) if hit_days else None,
                "hit_days_median": median(hit_days) if hit_days else None,
            })
    return output


def _combination_rows(target_records, univariate_rows):
    # Exploratory gate: a category must have n>=30 and >=1.20x baseline lift
    # for at least two of the three outcomes. Only a small lexical, not
    # performance-ranked, set of cross-dimension pairs is evaluated.
    evidence = Counter()
    for row in univariate_rows:
        if row["feature_n"] >= MIN_COMBINATION_N and (row["relative_lift"] or 0) >= MIN_LIFT:
            evidence[(row["feature"], row["category"]) ] += 1
    eligible = sorted(key for key, n in evidence.items() if n >= 2)
    pairs = []
    for i, left in enumerate(eligible):
        for right in eligible[i + 1:]:
            if left[0] != right[0]:
                pairs.append((left, right))
                if len(pairs) >= MAX_COMBINATIONS:
                    break
        if len(pairs) >= MAX_COMBINATIONS:
            break
    output = []
    for target, records in target_records.items():
        complete = [r for r in records if r["status"] in {"HIT", "NOT_HIT"}]
        baseline = sum(r["status"] == "HIT" for r in complete) / len(complete) if complete else None
        for left, right in pairs:
            group = [r for r in complete if r["features"].get(left[0]) == left[1]
                     and r["features"].get(right[0]) == right[1]]
            if len(group) < MIN_COMBINATION_N:
                continue
            hit_n = sum(r["status"] == "HIT" for r in group)
            adverse = [r["adverse_pct"] for r in group if r["adverse_pct"] is not None]
            output.append({"target": target, "feature_1": left[0], "category_1": left[1],
                           "feature_2": right[0], "category_2": right[1], "n": len(group),
                           "success_n": hit_n, "success_rate": hit_n / len(group),
                           "baseline_success_rate": baseline,
                           "relative_lift": (hit_n / len(group) / baseline) if baseline else None,
                           "max_adverse_mean_pct": mean(adverse) if adverse else None,
                           "combination_selection_note": "exploratory, predeclared n/lift gate; not causal or validated"})
    return output


def _read_calendar(path, cutoff):
    obj = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = obj.get("rows") if isinstance(obj, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("TAIEX_CALENDAR_ROWS_MISSING")
    days = sorted({str(row.get("date", row.get("day", row.get("trade_date", ""))))[:10]
                   for row in rows if isinstance(row, dict)})
    days = [d for d in days if len(d) == 10 and d <= cutoff]
    if cutoff not in days:
        raise RuntimeError(f"FIXED_CUTOFF_NOT_IN_TAIEX_CALENDAR:{cutoff}")
    return days


def _open_ro(db_path):
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _find_f15(root, key):
    day, symbol, signal_class, _ = key
    folder = Path(root) / day
    if not folder.is_dir():
        return None, "F15_DAY_DIRECTORY_MISSING"
    found = []
    for path in folder.glob(f"{symbol}_{signal_class}_*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        event = record.get("production_event_snapshot") or {}
        if _record_identity(record) == key and event.get("line_sent") is True:
            found.append(record)
    if len(found) != 1:
        return None, "F15_IDENTITY_MISSING_OR_AMBIGUOUS"
    return found[0], None


def _send_minute(event):
    raw = event.get("line_sent_at_utc") or event.get("line_sent_at")
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        from zoneinfo import ZoneInfo
        return parsed.astimezone(ZoneInfo("Asia/Taipei")).strftime("%H:%M")
    except (ValueError, TypeError):
        return None


def _valid_ohlc(values):
    try:
        op, high, low, close = [float(v) for v in values]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) and v > 0 for v in (op, high, low, close)):
        return None
    if high < max(op, close) or low > min(op, close):
        return None
    return {"open": op, "high": high, "low": low, "close": close}


def _load_post_send_minutes(record, key, entry):
    event = record.get("production_event_snapshot") or {}
    sent = _send_minute(event)
    if sent is None:
        return None, "LINE_SENT_TIME_MISSING_OR_INVALID"
    bars = record.get("trajectory_raw_1m")
    if not isinstance(bars, list):
        return None, "F15_MINUTES_MISSING"
    selected = []
    for bar in bars:
        day = str(bar.get("date", key[0]))[:10]
        minute = str(bar.get("minute", ""))[:5]
        if day != key[0] or minute <= sent:
            continue
        candle = _valid_ohlc((bar.get("open"), bar.get("high"), bar.get("low"), bar.get("close")))
        if candle is None:
            return None, "INVALID_POST_SEND_MINUTE_OHLC"
        candle.update({"minute": minute, "day_index": 0})
        selected.append(candle)
    selected.sort(key=lambda r: r["minute"])
    if not selected:
        return None, "NO_POST_SEND_MINUTE_BARS"
    if not math.isclose(selected[0]["open"], entry, rel_tol=1e-8, abs_tol=1e-6):
        return None, "ENTRY_PRICE_MISMATCH"
    return selected, None


def _future_daily(connection, symbol, days):
    if not days:
        return {}, [], None
    marks = ",".join("?" for _ in days)
    rows = connection.execute(
        "SELECT day,open,high,low,close FROM daily_ohlcv "
        f"WHERE symbol=? AND day IN ({marks}) ORDER BY day", (symbol, *days)
    ).fetchall()
    output = {}
    for row in rows:
        d = str(row[0])[:10]
        if d in output:
            return None, [], f"DUPLICATE_DAILY_BAR:{d}"
        candle = _valid_ohlc(row[1:])
        if candle is None:
            return None, [], f"INVALID_DAILY_OHLC:{d}"
        output[d] = candle
    missing = [d for d in days if d not in output]
    return output, missing, None


def _path_metrics(entry, minutes, daily, future_days, horizon):
    """D0 is post-send 1m only; D1..Dn use existing completed daily OHLC."""
    steps = []
    running_high = entry
    running_low = entry
    peak_day = 0
    peak_value = entry
    adverse_before_peak = 0.0
    peak_bar_low_return = None
    peak_order_unknown = False
    d0_close = minutes[-1]["close"]
    for bar in minutes:
        if bar["high"] > running_high:
            adverse_before_peak = (running_low / entry - 1) * 100
            peak_day = 0
            peak_value = bar["high"]
            peak_bar_low_return = (bar["low"] / entry - 1) * 100
            peak_order_unknown = True
        running_high = max(running_high, bar["high"])
        running_low = min(running_low, bar["low"])
    steps.append({"day": 0, "mfe_pct": (running_high / entry - 1) * 100,
                  "new_upside_pct": (running_high / entry - 1) * 100,
                  "close": d0_close, "peak_day": peak_day,
                  "adverse_before_peak_pct": adverse_before_peak,
                  "peak_bar_low_return_pct": peak_bar_low_return,
                  "peak_bar_order_unknown": peak_order_unknown,
                  "peak_value": peak_value,
                  "running_low_pct": (running_low / entry - 1) * 100})
    previous_mfe = steps[-1]["mfe_pct"]
    for index, day in enumerate(future_days[:horizon], 1):
        bar = daily[day]
        if bar["high"] > running_high:
            adverse_before_peak = (running_low / entry - 1) * 100
            peak_day = index
            peak_value = bar["high"]
            peak_bar_low_return = (bar["low"] / entry - 1) * 100
            peak_order_unknown = True
        running_high = max(running_high, bar["high"])
        running_low = min(running_low, bar["low"])
        mfe = (running_high / entry - 1) * 100
        steps.append({"day": index, "mfe_pct": mfe,
                      "new_upside_pct": mfe - previous_mfe,
                      "close": bar["close"], "peak_day": peak_day,
                      "adverse_before_peak_pct": adverse_before_peak,
                      "peak_bar_low_return_pct": peak_bar_low_return,
                      "peak_bar_order_unknown": peak_order_unknown,
                      "peak_value": peak_value,
                      "running_low_pct": (running_low / entry - 1) * 100})
        previous_mfe = mfe
    return steps


def _quantile(values, q):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def _pearson(xs, ys):
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pairs) < 2:
        return None
    xbar = mean(x for x, _ in pairs)
    ybar = mean(y for _, y in pairs)
    numerator = sum((x - xbar) * (y - ybar) for x, y in pairs)
    denominator = math.sqrt(sum((x - xbar) ** 2 for x, _ in pairs) *
                            sum((y - ybar) ** 2 for _, y in pairs))
    return numerator / denominator if denominator else None


def _describe(values, prefix):
    vals = [v for v in values if v is not None]
    return {
        f"{prefix}_n": len(vals), f"{prefix}_mean_pct": mean(vals) if vals else None,
        f"{prefix}_median_pct": median(vals) if vals else None,
        f"{prefix}_p25_pct": _quantile(vals, .25), f"{prefix}_p75_pct": _quantile(vals, .75),
        f"{prefix}_p90_pct": _quantile(vals, .90),
    }


def _study2_summaries(paths, all_signals, as_of):
    groups = defaultdict(list)
    for row in paths:
        key = row["identity"]
        for group in ("ALL", row["signal_class"], row["quality_group"]):
            if group in QUALITY_GROUPS or group in {"ALL", "P1", "A", "B", "C"}:
                groups[(row["market_regime"], group)].append(row)
        # Explicitly include each quality group and each grade without treating
        # UNKNOWN as NOT_FOUR.
    summary = []
    for regime in REGIMES:
        for group in QUALITY_GROUPS:
            selected = groups.get((regime, group), [])
            for horizon in HORIZONS:
                mature = [r for r in selected if r["steps"] and len(r["steps"]) > horizon]
                endpoint = [r["steps"][horizon] for r in mature]
                mfe = [s["mfe_pct"] for s in endpoint]
                peak_days = [s["peak_day"] for s in endpoint]
                adverse = [s["adverse_before_peak_pct"] for s in endpoint]
                giveback = [s["mfe_pct"] - ((s["close"] / r["entry_price"] - 1) * 100)
                            for r, s in zip(mature, endpoint)]
                peak_draw = [((s["close"] / s["peak_value"] - 1) * 100)
                             for s in endpoint if s["peak_value"]]
                summary.append({
                    "market_regime": regime, "group": group, "horizon": f"D{horizon}",
                    "input_n": sum(1 for r in all_signals
                                    if r["market_regime"] == regime and
                                    (group == "ALL" or r["signal_class"] == group or r["quality_group"] == group)),
                    "mature_valid_n": len(mature),
                    "not_mature_or_invalid_n": max(0, sum(1 for r in all_signals
                                    if r["market_regime"] == regime and
                                    (group == "ALL" or r["signal_class"] == group or r["quality_group"] == group)) - len(mature)),
                    **_describe(mfe, "mfe"),
                    "peak_days_n": len(peak_days),
                    "peak_day_mean": mean(peak_days) if peak_days else None,
                    "peak_day_median": median(peak_days) if peak_days else None,
                    "mfe_peak_day_pearson_r": _pearson(mfe, peak_days),
                    "small_sample_flag": len(mature) < MIN_COMBINATION_N,
                    "adverse_before_peak_mean_pct": mean(adverse) if adverse else None,
                    "adverse_before_peak_median_pct": median(adverse) if adverse else None,
                    "giveback_from_mfe_mean_pct": mean(giveback) if giveback else None,
                    "giveback_from_mfe_median_pct": median(giveback) if giveback else None,
                    "peak_to_close_mean_pct": mean(peak_draw) if peak_draw else None,
                    "ohlc_peak_bar_order_unknown_n": sum(bool(s["peak_bar_order_unknown"]) for s in endpoint),
                    "interpretation": "ex-post maximum extension; not executable return or target advice",
                })
    # Compare each non-baseline group's horizon mean against same-regime ALL.
    baselines = {(r["market_regime"], r["horizon"]): r for r in summary if r["group"] == "ALL"}
    for row in summary:
        base = baselines.get((row["market_regime"], row["horizon"]))
        row["market_all_mfe_mean_pct"] = base.get("mfe_mean_pct") if base else None
        row["mfe_mean_delta_vs_market_all_pct"] = (
            row["mfe_mean_pct"] - base["mfe_mean_pct"]
            if row["mfe_mean_pct"] is not None and base and base.get("mfe_mean_pct") is not None else None)
        row["mfe_median_delta_vs_market_all_pct"] = (
            row["mfe_median_pct"] - base["mfe_median_pct"]
            if row["mfe_median_pct"] is not None and base and base.get("mfe_median_pct") is not None else None)
    return summary


def _run(args):
    root = Path(args.root)
    run_dir = Path(args.run_dir)
    out = Path(args.out)
    require_paths = _input_paths(root, run_dir, args.market_helper)
    missing = _missing_required_inputs(require_paths)
    if missing:
        raise RuntimeError("MISSING_INPUTS " + ";".join(missing))
    if out.exists():
        raise RuntimeError(f"OUTPUT_EXISTS_REFUSE_OVERWRITE:{out}")
    cutoff = args.cutoff
    date.fromisoformat(cutoff)

    all_rows = _read_csv(require_paths["all_valid"])
    indicator_rows = _read_csv(require_paths["indicators"])
    mature_rows = _read_csv(require_paths["mature_d5"])
    quality_rows = _read_csv(require_paths["quality"])
    evaluated, actual_quality = _validate_cohort(all_rows, indicator_rows, mature_rows, quality_rows, cutoff)
    quality_summary = {}
    quality_summary_path = require_paths["quality_summary"]
    if quality_summary_path.is_file():
        loaded_summary = json.loads(quality_summary_path.read_text(encoding="utf-8"))
        if isinstance(loaded_summary, dict):
            quality_summary = loaded_summary

    labels = _load_original_market_labels(require_paths["market_json"], require_paths["market_py"],
                                          require_paths["market_helper"])
    (market_assignments, market_audit, market_reasons, market_counts,
     previous_market_counts, previous_market_unknown_reasons,
     legacy_market_unknown_rows) = _market_audit(all_rows, labels)
    indicator_by_key = {_identity(r): r for r in indicator_rows}
    quality_by_key = {_identity(r): str(r.get("quality_group") or "UNKNOWN").upper()
                      for r in quality_rows}
    mature_by_key = {_identity(r): r for r in mature_rows}

    records_by_target = {"NEAR_LIMIT_D0_D1": [], "MFE_10PCT_D3": [], "MFE_20PCT_D5": []}
    features_by_key = {}
    for row in all_rows:
        key = _identity(row)
        ind = indicator_by_key.get(key, {})
        _, regime, _ = market_assignments[key]
        quality = quality_by_key.get(key, "UNKNOWN")
        features = _feature_values({**row, **ind}, quality, regime)
        features_by_key[key] = features
        near_status = _outcome_status(row, "near_limit_2day_proxy")
        if near_status in {"HIT", "NOT_HIT"}:
            records_by_target["NEAR_LIMIT_D0_D1"].append({
                "identity": key, "features": features, "status": near_status,
                "adverse_pct": _outcome_adverse(row, "near_limit_2day_proxy", near_status),
                "hit_days": _outcome_days(row, "near_limit_2day_proxy"),
            })
        d3_status = _outcome_status(ind, "hit_10pct_d3")
        if d3_status in {"HIT", "NOT_HIT"}:
            records_by_target["MFE_10PCT_D3"].append({
                "identity": key, "features": features, "status": d3_status,
                "adverse_pct": _outcome_adverse(ind, "hit_10pct_d3", d3_status),
                "hit_days": _outcome_days(ind, "hit_10pct_d3"),
            })
        mature = mature_by_key.get(key)
        if mature:
            d5_status = _outcome_status(mature, "hit_20pct_d5")
            if d5_status in {"HIT", "NOT_HIT"}:
                records_by_target["MFE_20PCT_D5"].append({
                    "identity": key, "features": features_by_key[key], "status": d5_status,
                    "adverse_pct": _outcome_adverse(mature, "hit_20pct_d5", d5_status),
                    "hit_days": _outcome_days(mature, "hit_20pct_d5"),
                })

    feature_rows = []
    labels_for_target = {
        "NEAR_LIMIT_D0_D1": "D0 and D1 close gains >=9.5% proxy; not confirmed limit-up",
        "MFE_10PCT_D3": "maximum favorable excursion reaches +10% within D3",
        "MFE_20PCT_D5": "maximum favorable excursion reaches +20% within D5",
    }
    for target, rows in records_by_target.items():
        feature_rows.extend(_feature_statistics(rows, target, labels_for_target[target]))
    combination_rows = _combination_rows(records_by_target, feature_rows)

    calendar = _read_calendar(require_paths["calendar"], cutoff)
    f15_root = require_paths["f15"]
    conn = sqlite3.connect(require_paths["db"].resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    outcome_paths = []
    path_unknown = Counter()
    try:
        for row in all_rows:
            key = _identity(row)
            entry = _num(row.get("entry_price"))
            if entry is None or entry <= 0:
                path_unknown["ENTRY_PRICE_INVALID"] += 1
                continue
            record, reason = _find_f15(f15_root, key)
            if record is None:
                path_unknown[reason] += 1
                continue
            minutes, reason = _load_post_send_minutes(record, key, entry)
            if minutes is None:
                path_unknown[reason] += 1
                continue
            after = [d for d in calendar if d > key[0]][:15]
            if not after:
                path_unknown["NO_FUTURE_SESSIONS"] += 1
                continue
            daily, missing_days, reason = _future_daily(conn, key[1], after)
            if daily is None:
                path_unknown[reason] += 1
                continue
            contiguous_days = []
            for day in after:
                if day not in daily:
                    break
                contiguous_days.append(day)
            if missing_days:
                path_unknown["MISSING_DAILY_SESSIONS"] += len(missing_days)
            steps = _path_metrics(entry, minutes, daily, contiguous_days, len(contiguous_days))
            raw_market, regime, market_reason = market_assignments[key]
            outcome_paths.append({
                "identity": key, "date": key[0], "stock_id": key[1],
                "signal_class": key[2], "recognition_time": key[3],
                "quality_group": quality_by_key.get(key, "UNKNOWN"),
                "market_regime": regime, "market_label_raw": raw_market,
                "market_mapping_reason": market_reason,
                "entry_price": entry, "steps": steps,
                "path_missing_sessions": missing_days,
            })
    finally:
        conn.close()

    # Window-specific mature summaries and a single fixed D15 cohort curve.
    summary2 = _study2_summaries(outcome_paths, [
        {"market_regime": market_assignments[_identity(r)][1],
         "signal_class": str(r.get("signal_type") or "UNKNOWN").upper(),
         "quality_group": quality_by_key.get(_identity(r), "UNKNOWN")}
        for r in all_rows
    ], cutoff)
    daily_curve = []
    d15_paths = [r for r in outcome_paths if len(r["steps"]) == 16]
    curve_groups = defaultdict(list)
    for row in d15_paths:
        for group in ("ALL", row["signal_class"], row["quality_group"]):
            curve_groups[(row["market_regime"], group)].append(row)
    for regime in REGIMES:
        for group in QUALITY_GROUPS:
            selected = curve_groups.get((regime, group), [])
            for day_index in range(16):
                values = [r["steps"][day_index]["mfe_pct"] for r in selected]
                new_values = [r["steps"][day_index]["new_upside_pct"] for r in selected]
                daily_curve.append({
                    "market_regime": regime, "group": group, "session": f"D{day_index}",
                    "common_d15_sample_n": len(selected),
                    **_describe(values, "cumulative_mfe"),
                    "daily_new_upside_mean_pct": mean(new_values) if new_values else None,
                    "daily_new_upside_median_pct": median(new_values) if new_values else None,
                })

    # Flatten per-signal paths, retaining exact D0..D15 curves only for D15-mature paths.
    detail_rows = []
    for row in outcome_paths:
        path_len = len(row["steps"])
        for horizon in HORIZONS:
            if path_len <= horizon:
                continue
            step = row["steps"][horizon]
            peak = step["peak_value"]
            close = step["close"]
            detail_rows.append({
                "date": row["date"], "stock_id": row["stock_id"], "signal_class": row["signal_class"],
                "recognition_time": row["recognition_time"], "market_regime": row["market_regime"],
                "market_label_raw": row["market_label_raw"], "quality_group": row["quality_group"],
                "entry_price": row["entry_price"], "horizon": f"D{horizon}",
                "max_favorable_excursion_pct": step["mfe_pct"],
                "daily_new_upside_pct": step["new_upside_pct"],
                "peak_day": step["peak_day"],
                "adverse_before_peak_pct": step["adverse_before_peak_pct"],
                "peak_bar_low_return_pct": step["peak_bar_low_return_pct"],
                "peak_bar_order_unknown": step["peak_bar_order_unknown"],
                "cutoff_close_return_pct": (close / row["entry_price"] - 1) * 100,
                "giveback_from_mfe_pct": step["mfe_pct"] - (close / row["entry_price"] - 1) * 100,
                "peak_to_close_pct": (close / peak - 1) * 100 if peak else None,
                "executable_return_claim": False,
            })

    # Build a compact manifest and write outputs only after validation.
    out_path = Path(args.out)
    if out_path.exists():
        raise RuntimeError(f"OUTPUT_EXISTS_REFUSE_OVERWRITE:{out_path}")
    out_path.mkdir(parents=True)
    _write_csv(out_path / "study1_feature_comparison.csv", feature_rows)
    _write_csv(out_path / "study1_supported_combinations.csv", combination_rows, [
        "target", "feature_1", "category_1", "feature_2", "category_2", "n",
        "success_n", "success_rate", "baseline_success_rate", "relative_lift",
        "max_adverse_mean_pct", "combination_selection_note"])
    _write_csv(out_path / "study2_market_upside_summary.csv", summary2)
    _write_csv(out_path / "study2_common_d15_daily_curve.csv", daily_curve)
    _write_csv(out_path / "study2_per_signal_horizon_detail.csv", detail_rows)
    _write_csv(out_path / "market_regime_source_audit.csv", market_audit)
    _write_csv(out_path / "market_mapping_unknown_signals.csv", [
        {"date": _identity(r)[0], "stock_id": _identity(r)[1],
         "signal_class": _identity(r)[2], "raw_label": market_assignments[_identity(r)][0],
         "reason": market_assignments[_identity(r)][2]}
        for r in all_rows if market_assignments[_identity(r)][2]])
    _write_csv(out_path / "market_legacy_unknown_audit.csv", legacy_market_unknown_rows)
    result = {
        "status": "PASS",
        "source_run": str(run_dir), "cutoff": cutoff,
        "input_counts": {"all_valid": len(all_rows), "indicator_rows": len(indicator_rows),
                         "indicator_evaluated": evaluated, "mature_d5": len(mature_rows),
                         "formal_quality_groups": actual_quality,
                         "signal_date_min": min(_identity(r)[0] for r in all_rows),
                         "signal_date_max": max(_identity(r)[0] for r in all_rows)},
        "study1_complete_n": {key: sum(r["status"] in {"HIT", "NOT_HIT"} for r in rows)
                              for key, rows in records_by_target.items()},
        "study2_path_valid_n": len(outcome_paths),
        "study2_common_d15_n": len(d15_paths),
        "market_raw_label_counts": dict(Counter(market_assignments[k][0] or "<NO_PAIR>"
                                                 for k in market_assignments)),
        "market_bucket_counts": market_counts,
        "market_unknown_reason_counts": market_reasons,
        "previous_market_bucket_counts": previous_market_counts,
        "previous_market_unknown_reason_counts": previous_market_unknown_reasons,
        "previous_unknown_audit_n": len(legacy_market_unknown_rows),
        "previous_weak_labels_misclassified_as_unknown_n": sum(
            _market_bucket(market_assignments[_identity(r)][0]) == "WEAK"
            and _previous_market_bucket(market_assignments[_identity(r)][0]) == "UNKNOWN"
            for r in all_rows),
        "previous_missing_market_pair_n": sum(
            market_assignments[_identity(r)][2] == "NO_ORIGINAL_RESEARCH_PAIR"
            for r in all_rows),
        "previous_unknown_mature_d5_n": sum(
            _previous_market_bucket(market_assignments[_identity(r)][0]) == "UNKNOWN"
            for r in mature_rows),
        "quality_source_commit": quality_summary.get("quality_source_commit"),
        "quality_summary_present": quality_summary_path.is_file(),
        "quality_source_commit_evidence": (
            "RECORDED_IN_SOURCE_SUMMARY" if quality_summary.get("quality_source_commit")
            else "NOT_RECORDED_IN_AVAILABLE_SOURCE_SUMMARY"),
        "recovery_manifest_policy": "Not required; source CSV identities, date range, row counts, maturity and classification counts are validated directly.",
        "market_mapping_note": "Original ordered research JSON/items pairing reused; exact weak label mapped to WEAK; missing source pairs and unrecognized labels remain UNKNOWN.",
        "d0_entry_policy": "first saved F15 1m bar strictly after line_sent minute; use saved entry price after equality validation",
        "study1_maturity_policy": "HIT/NOT_HIT only; CENSORED and UNKNOWN are not failures; D5 uses the verified mature-D5 cohort",
        "study2_curve_policy": "D0 post-send minutes, D1-D15 existing SQLite daily highs; daily curve uses one common D15-complete cohort",
        "intraday_order": "OHLC high/low ordering unknown; peak-bar low is reported separately; no same-bar ordering assumed",
        "maximum_extension_warning": "Ex-post MFE is not an executable return, fixed target, or trading recommendation.",
        "sqlite": "URI mode=ro with PRAGMA query_only=ON",
        "outputs": {p.name: str(p) for p in out_path.iterdir() if p.is_file()},
    }
    (out_path / "summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("MARKET LABEL AUDIT | RAW LABEL | BUCKET | N")
    for row in market_audit:
        print(f"{row['original_market_label']} | {row['mapped_regime']} | {row['n_signals']}")
    print(f"UNKNOWN REASONS={json.dumps(market_reasons, ensure_ascii=False)}")
    print("STUDY1 | TARGET | COMPLETE N | SUCCESS N")
    for key, rows in records_by_target.items():
        complete = [r for r in rows if r["status"] in {"HIT", "NOT_HIT"}]
        print(f"{key} | {len(complete)} | {sum(r['status']=='HIT' for r in complete)}")
    print(f"STUDY2 path-valid={len(outcome_paths)}; common D15 cohort={len(d15_paths)}")
    print(f"OUTPUT={out_path}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(DEFAULT_ROOT))
    parser.add_argument("--run-dir", default=str(DEFAULT_RUN))
    parser.add_argument("--cutoff", default=DEFAULT_CUTOFF)
    parser.add_argument("--out", required=True)
    parser.add_argument("--market-helper", default=str(Path(__file__).with_name("quality_profit_target_research_v1.py")))
    args = parser.parse_args()
    try:
        _run(args)
    except Exception as exc:
        raise SystemExit(f"STOP: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()

