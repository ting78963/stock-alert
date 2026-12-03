"""Compare take-profit targets with a shared close-below-10MA defense.

Render Worker Shell research runner. Reads the mature-D5 cohort, F15, the
TAIEX session calendar, and daily_ohlcv in SQLite read-only mode. Outputs are
written only under /tmp. It does not change signal membership or source data.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import runpy
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

ROOT = Path("/var/data/stock-alert")
BASE = Path("/tmp/quality_exploratory_v1")
DEFAULT_INPUT = BASE / "quality_advantage_mature_d5_v1" / "quality_advantage_mature_d5_signals.csv"
DEFAULT_F15 = ROOT / "f15_eod" / "trajectory_v1"
DEFAULT_DB = ROOT / "shared_history_stage_v1.sqlite3"
DEFAULT_CALENDAR = ROOT / "market_data" / "taiex_daily.json"
DEFAULT_MARKET_JSON = ROOT / "research" / "quality_v1" / "b_signal_research_v1.json"
DEFAULT_MARKET_PY = ROOT / "research" / "quality_v1" / "class_research_v2.py"
DEFAULT_OUT = Path("/tmp/quality_profit_target_v1")
EXPECTED_TOTAL = 518
EXPECTED_GROUPS = {"NOT_FOUR": 344, "PURE_FOUR": 166, "SIX": 4, "UNKNOWN": 4}
FIXED_TARGETS = (5, 10, 15, 20, 25, 30)
BASELINE_TARGET_BY_CLASS = {"P1": 10, "A": 10, "B": 15, "C": 20}
BUY_FEE = SELL_FEE = 0.001425
TAX_DAY = 0.0015
TAX_NORMAL = 0.003
TPE = ZoneInfo("Asia/Taipei")
QUALITY_GROUPS = ("ALL", "PURE_FOUR", "SIX", "NOT_FOUR", "UNKNOWN")


def _number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _identity(row):
    key = (str(row.get("date", ""))[:10], str(row.get("stock_id", "")).zfill(4),
           str(row.get("signal_type", "")).upper(), str(row.get("recognition_time", ""))[:5])
    return key if all(key) else None


def _record_identity(record):
    ident = record.get("identity") or {}
    key = (str(ident.get("date", ""))[:10], str(ident.get("stock_id", "")).zfill(4),
           str(ident.get("signal_class", "")).upper(),
           str(ident.get("recognition_time", ""))[:5])
    return key if all(key) else None


def _walk_raw_research(obj):
    if isinstance(obj, dict):
        if all(field in obj for field in ("entry_time", "stock_id", "date", "signal_class")):
            yield obj
        else:
            for value in obj.values():
                if isinstance(value, (dict, list)):
                    yield from _walk_raw_research(value)
    elif isinstance(obj, list):
        for value in obj:
            if isinstance(value, (dict, list)):
                yield from _walk_raw_research(value)


def _original_market_labels(raw_path, python_path):
    """Reuse the established ordered raw-JSON/items pairing; do not reclassify market state."""
    raw_obj = json.loads(Path(raw_path).read_text(encoding="utf-8"))
    namespace = runpy.run_path(str(python_path), run_name="_quality_profit_target_original_items")
    items = namespace.get("items")
    if not isinstance(items, list):
        raise RuntimeError("ORIGINAL_MARKET_ITEMS_MISSING")
    raw_rows = sorted(_walk_raw_research(raw_obj), key=lambda row: str(row["entry_time"]))
    unique, seen = [], set()
    for row in raw_rows:
        identity = (str(row["stock_id"]).zfill(4), str(row["date"])[:10])
        if identity not in seen:
            seen.add(identity)
            unique.append(row)
    if len(unique) != len(items):
        raise RuntimeError(f"ORIGINAL_MARKET_PAIR_COUNT:{len(unique)}!={len(items)}")
    labels = {}
    for index, (raw, item) in enumerate(zip(unique, items), 1):
        day = str(raw["date"])[:10]
        symbol = str(raw["stock_id"]).zfill(4)
        signal_class = str(raw["signal_class"]).upper()
        if day != str(item.get("date", ""))[:10] or signal_class != str(item.get("signal", "")).upper():
            raise RuntimeError(f"ORIGINAL_MARKET_PAIR_MISMATCH:{index}")
        if "market" not in item:
            raise RuntimeError(f"ORIGINAL_MARKET_LABEL_MISSING:{index}")
        labels[(day, symbol, signal_class)] = str(item["market"])
    return labels


def _read_calendar(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = value.get("rows") if isinstance(value, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("TAIEX_CALENDAR_ROWS_MISSING")
    days = sorted({str(row.get("date", row.get("day", row.get("trade_date", ""))))[:10]
                   for row in rows if isinstance(row, dict)})
    days = [day for day in days if len(day) == 10]
    if not days:
        raise RuntimeError("TAIEX_CALENDAR_EMPTY")
    return days


def _latest_completed_session(calendar, today=None):
    """Avoid treating a current-day partial daily candle as a completed session."""
    today = today or datetime.now(TPE).date().isoformat()
    completed = [day for day in calendar if day < today]
    if not completed:
        raise RuntimeError("NO_PRIOR_COMPLETED_TAIEX_SESSION")
    return completed[-1]


def _connect_readonly(path):
    path = Path(path)
    if not path.is_file():
        raise RuntimeError(f"SQLITE_MISSING {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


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
        return parsed.astimezone(TPE).strftime("%H:%M")
    except (TypeError, ValueError):
        return None


def _ohlc(values):
    try:
        op, high, low, close = [float(value) for value in values]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) and v > 0 for v in (op, high, low, close)):
        return None
    if high < max(op, close) or low > min(op, close):
        return None
    return {"open": op, "high": high, "low": low, "close": close}


def _daily_path(conn, symbol, signal_day, as_of, calendar):
    prior_sessions = [day for day in calendar if day < signal_day][-9:]
    if len(prior_sessions) != 9:
        return None, "TAIEX_PRE_SIGNAL_SESSIONS_LT_9"
    prior_placeholders = ",".join("?" for _ in prior_sessions)
    prior = conn.execute(
        "SELECT day,open,high,low,close FROM daily_ohlcv "
        f"WHERE symbol=? AND day IN ({prior_placeholders}) ORDER BY day", (symbol, *prior_sessions)
    ).fetchall()
    if len(prior) != 9 or len({str(row[0])[:10] for row in prior}) != 9:
        return None, "PRE_SIGNAL_DAILY_HISTORY_MISSING_OR_DUPLICATE"
    prior_closes = [_number(row[4]) for row in prior]
    if any(value is None or value <= 0 for value in prior_closes):
        return None, "INVALID_PRE_SIGNAL_DAILY_CLOSE"

    days = [day for day in calendar if signal_day <= day <= as_of]
    if not days or days[0] != signal_day:
        return None, "SIGNAL_DAY_NOT_IN_TAIEX_CALENDAR"
    placeholders = ",".join("?" for _ in days)
    rows = conn.execute(
        "SELECT day,open,high,low,close FROM daily_ohlcv "
        f"WHERE symbol=? AND day IN ({placeholders}) ORDER BY day", (symbol, *days)
    ).fetchall()
    if len(rows) != len(days) or len({str(row[0])[:10] for row in rows}) != len(rows):
        return None, "DAILY_PATH_MISSING_OR_DUPLICATE_ROWS"
    by_day = {}
    for row in rows:
        candle = _ohlc(row[1:])
        if candle is None:
            return None, f"INVALID_DAILY_OHLC:{row[0]}"
        by_day[str(row[0])[:10]] = candle
    missing = [day for day in days if day not in by_day]
    if missing:
        return None, "DAILY_PATH_GAP:" + ",".join(missing[:5])

    closes = list(prior_closes)
    for day in days:
        closes.append(by_day[day]["close"])
        # This is a close-time value: current day's completed close and nine prior closes.
        by_day[day]["ma10"] = mean(closes[-10:]) if len(closes) >= 10 else None
    return {"days": days, "daily": by_day, "prior_closes": prior_closes}, None


def _post_send_minutes(record, key, entry):
    event = record.get("production_event_snapshot") or {}
    sent = _send_minute(event)
    if sent is None:
        return None, "LINE_SENT_TIME_MISSING_OR_INVALID"
    raw = record.get("trajectory_raw_1m")
    if not isinstance(raw, list):
        return None, "F15_MINUTES_MISSING"
    day = key[0]
    bars = sorted((bar for bar in raw
                   if str(bar.get("date", day))[:10] == day
                   and str(bar.get("minute", ""))[:5] > sent),
                  key=lambda bar: str(bar.get("minute", ""))[:5])
    if not bars:
        return None, "NO_POST_SEND_MINUTE_BARS"
    first_open = _number(bars[0].get("open"))
    if first_open is None or not math.isclose(first_open, entry, rel_tol=1e-8, abs_tol=1e-6):
        return None, "ENTRY_OPEN_MISMATCH"
    normalized = []
    for bar in bars:
        candle = _ohlc((bar.get("open"), bar.get("high"), bar.get("low"), bar.get("close")))
        if candle is None:
            return None, "INVALID_POST_SEND_MINUTE_OHLC"
        normalized.append({**candle, "minute": str(bar.get("minute", ""))[:5]})
    return normalized, None


def _session_days_held(days, exit_day):
    return max(1, exit_day + 1) if exit_day is not None else max(1, len(days))


def _target_price(entry, target_pct):
    return None if target_pct is None else entry * (1 + target_pct / 100.0)


def _net_return(entry, sell, same_day):
    sell_tax = TAX_DAY if same_day else TAX_NORMAL
    return ((sell * (1 - SELL_FEE - sell_tax)) /
            (entry * (1 + BUY_FEE)) - 1) * 100.0


def _walk_policy(key, quality_group, market_regime, signal_class, entry,
                 path, minute_bars, target_pct, policy, cutoff_day):
    days, daily = path["days"], path["daily"]
    target = _target_price(entry, target_pct)
    exit_day = None
    sell = None
    reason = None
    target_hit = False if target_pct is not None else None
    pending_defense_exit = False
    mae = 0.0
    uncertain = False
    price_points = []

    for index, day in enumerate(days):
        candle = daily[day]
        if pending_defense_exit:
            if target is not None and candle["open"] >= target:
                target_hit = True
                exit_day, sell, reason = index, candle["open"], "TARGET_AND_10MA_DEFENSE_GAP_OPEN"
            else:
                exit_day, sell, reason = index, candle["open"], "CLOSE_BELOW_10MA_NEXT_OPEN"
            price_points.append(sell)
            break

        if index == 0:
            bars = minute_bars
            for bar in bars:
                if target is not None and bar["open"] >= target:
                    target_hit = True
                    exit_day, sell, reason = index, bar["open"], "TARGET_GAP_OPEN"
                    break
                price_points.append(bar["low"])
                if target is not None and bar["high"] >= target:
                    target_hit = True
                    exit_day, sell, reason = index, target, "TARGET_INTRADAY"
                    # OHLC cannot identify whether that minute's low came before the high.
                    uncertain = uncertain or bar["low"] < bar["high"]
                    break
            if exit_day is not None:
                break
        else:
            if target is not None and candle["open"] >= target:
                target_hit = True
                exit_day, sell, reason = index, candle["open"], "TARGET_GAP_OPEN"
                price_points.append(candle["open"])
                break
            price_points.append(candle["low"])
            if target is not None and candle["high"] >= target:
                target_hit = True
                exit_day, sell, reason = index, target, "TARGET_DAILY_HIGH"
                uncertain = True
                break

        # 10MA defense is evaluated only after a completed daily close.
        ma10 = candle["ma10"]
        if ma10 is None:
            return {"status": "UNKNOWN", "reason": "MA10_UNAVAILABLE"}
        if candle["close"] < ma10:
            pending_defense_exit = True

    observed_days = len(days)
    is_open = exit_day is None
    if is_open:
        mark = daily[days[-1]]["close"]
        state = "DEFENSE_EXIT_PENDING_NEXT_OPEN" if pending_defense_exit else "OPEN_AT_COMMON_CUTOFF"
        gross_mark = mark
        # Open positions are marked at the common cutoff with estimated normal exit costs;
        # these values remain explicitly unrealized and are never mixed into closed-only stats.
        net_mark = _net_return(entry, gross_mark, False)
        held = _session_days_held(days, None)
        exit_date = None
        sell_price = None
        realized_net = None
    else:
        same_day = exit_day == 0
        state = "CLOSED"
        held = _session_days_held(days, exit_day)
        exit_date = days[exit_day]
        sell_price = sell
        realized_net = _net_return(entry, sell, same_day)
        net_mark = None

    if price_points:
        mae = min((value / entry - 1) * 100.0 for value in price_points)
    else:
        mae = 0.0
    return {
        "status": "OK", "observation_cutoff": cutoff_day,
        "quality_group": quality_group, "market_regime": market_regime,
        "signal_class": signal_class, "date": key[0], "stock_id": key[1],
        "recognition_time": key[3], "policy": policy,
        "target_pct": target_pct if target_pct is not None else "NO_FIXED_TARGET",
        "entry_price": entry, "state": state, "exit_date": exit_date,
        "exit_price": sell_price, "exit_reason": reason or state,
        "held_trading_days": held, "target_hit": target_hit,
        "realized_net_return_pct": realized_net,
        "unrealized_net_mark_pct": net_mark,
        "comparison_net_return_pct": realized_net if realized_net is not None else net_mark,
        "comparison_return_kind": "REALIZED" if realized_net is not None else "UNREALIZED_MARK",
        "holding_mae_pct": mae, "target_day_ohlc_order_unknown": uncertain,
        "target_day_risk_note": "TARGET_DAY_OHLC_ORDER_UNKNOWN" if uncertain else "",
        "data_end_reason": "COMMON_CUTOFF:" + cutoff_day if is_open else "EXITED",
    }


def _market_bucket(value):
    text = str(value or "").strip()
    aliases = {
        "BULL": "BULL", "BULLISH": "BULL", "多頭": "BULL", "偏多": "BULL",
        "BEAR": "BEAR", "BEARISH": "BEAR", "空頭": "BEAR", "偏空": "BEAR",
        "SIDEWAYS": "SIDEWAYS", "NEUTRAL": "SIDEWAYS", "盤整": "SIDEWAYS", "中性": "SIDEWAYS",
    }
    return aliases.get(text.upper(), aliases.get(text, "UNKNOWN"))


def _summary(rows):
    n = len(rows)
    closed = [row for row in rows if row["state"] == "CLOSED"]
    open_rows = [row for row in rows if row["state"] != "CLOSED"]
    returns = [row["comparison_net_return_pct"] for row in rows]
    held = [row["held_trading_days"] for row in rows]
    mae = [row["holding_mae_pct"] for row in rows]
    realized = [row["realized_net_return_pct"] for row in closed]
    target_rows = [row for row in rows if row["target_hit"] is not None]
    hits = sum(row["target_hit"] is True for row in target_rows)
    total_days = sum(held)
    total_return = sum(returns)
    return {
        "n_signals": n, "n_closed": len(closed), "n_open_or_pending": len(open_rows),
        "target_hit_n": hits,
        "target_hit_valid_n": len(target_rows) if target_rows else 0,
        "target_hit_rate": hits / len(target_rows) if target_rows else None,
        "comparison_net_return_n": len(returns),
        "comparison_net_return_mean_pct": mean(returns) if returns else None,
        "comparison_profit_rate": sum(value > 0 for value in returns) / n if n else None,
        "comparison_return_kind_counts": {
            "REALIZED": sum(row["comparison_return_kind"] == "REALIZED" for row in rows),
            "UNREALIZED_MARK": sum(row["comparison_return_kind"] == "UNREALIZED_MARK" for row in rows)},
        "average_held_trading_days": mean(held) if held else None,
        "capital_efficiency_pct_per_position_day": total_return / total_days if total_days else None,
        "holding_mae_n": len(mae), "average_holding_mae_pct": mean(mae) if mae else None,
        "closed_realized_net_n": len(realized),
        "closed_realized_net_mean_pct": mean(realized) if realized else None,
        "closed_realized_profit_rate": sum(value > 0 for value in realized) / len(realized) if realized else None,
        "target_day_ohlc_order_unknown_n": sum(row["target_day_ohlc_order_unknown"] for row in rows),
    }


def _write_csv(path, rows):
    fields = sorted({key for row in rows for key in row})
    with Path(path).open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _fmt(value, suffix=""):
    return f"{value:.2f}{suffix}" if value is not None else "n/a"


def _build_policies(signal_class):
    policies = [(f"FIXED_TP_{value}", value) for value in FIXED_TARGETS]
    policies.append(("NO_FIXED_TP", None))
    baseline = BASELINE_TARGET_BY_CLASS.get(str(signal_class).upper())
    if baseline is None:
        return None, policies
    return ("ORIGINAL_GRADE_TARGET", baseline), policies


def run(input_csv=DEFAULT_INPUT, f15_root=DEFAULT_F15, db_path=DEFAULT_DB,
        calendar_path=DEFAULT_CALENDAR, out=DEFAULT_OUT, expected_total=EXPECTED_TOTAL,
        expected_groups=None, as_of=None, market_json=DEFAULT_MARKET_JSON,
        market_python=DEFAULT_MARKET_PY):
    input_csv, f15_root, db_path, calendar_path, out, market_json, market_python = map(
        Path, (input_csv, f15_root, db_path, calendar_path, out, market_json, market_python))
    expected_groups = dict(EXPECTED_GROUPS if expected_groups is None else expected_groups)
    for path in (input_csv, f15_root, db_path, calendar_path):
        if not path.exists():
            raise RuntimeError(f"STOP_MISSING_SOURCE {path}")
    with input_csv.open(newline="", encoding="utf-8-sig") as handle:
        signals = list(csv.DictReader(handle))
    if expected_total is not None and len(signals) != expected_total:
        raise RuntimeError(f"STOP_INPUT_COUNT expected={expected_total} actual={len(signals)}")
    counts = Counter(str(row.get("quality_group") or "UNKNOWN") for row in signals)
    actual = {group: counts.get(group, 0) for group in expected_groups}
    if actual != expected_groups or sum(actual.values()) != len(signals):
        raise RuntimeError(f"STOP_QUALITY_GROUP_COUNTS expected={expected_groups} actual={actual}")
    keys = [_identity(row) for row in signals]
    if any(key is None for key in keys) or len(keys) != len(set(keys)):
        raise RuntimeError("STOP_INVALID_OR_DUPLICATE_SIGNAL_IDENTITY")
    unsupported_classes = sorted({key[2] for key in keys
                                  if key[2] not in BASELINE_TARGET_BY_CLASS})
    if unsupported_classes:
        raise RuntimeError(f"STOP_ORIGINAL_GRADE_TARGET_UNDEFINED:{unsupported_classes}")
    has_input_market_labels = all(str(row.get("market_regime") or "").strip()
                                  for row in signals)
    original_labels = {}
    if not has_input_market_labels and market_json.is_file() and market_python.is_file():
        original_labels = _original_market_labels(market_json, market_python)
    market_sources = {}
    for row, key in zip(signals, keys):
        source = str(row.get("market_regime") or "").strip()
        if not source:
            source = original_labels.get((key[0], key[1], key[2]), "UNKNOWN")
        market_sources[key] = source
    calendar = _read_calendar(calendar_path)
    cutoff = as_of if as_of else _latest_completed_session(calendar)
    if cutoff not in calendar:
        raise RuntimeError("STOP_AS_OF_NOT_TAIEX_SESSION")
    as_of_days = [day for day in calendar if day <= cutoff]
    out.mkdir(parents=True, exist_ok=True)

    connection = _connect_readonly(db_path)
    trades, unknown_rows = [], []
    try:
        for row, key in zip(signals, keys):
            quality = str(row.get("quality_group") or "UNKNOWN").upper()
            raw_market = market_sources[key]
            market = _market_bucket(raw_market)
            if quality not in QUALITY_GROUPS[1:]:
                unknown_rows.append({"date": key[0], "stock_id": key[1],
                                     "quality_group": quality, "market_regime": market,
                                     "reason": "QUALITY_GROUP_UNKNOWN"})
                continue
            if key[0] > cutoff:
                unknown_rows.append({"date": key[0], "stock_id": key[1],
                                     "quality_group": quality, "market_regime": market,
                                     "reason": "SIGNAL_AFTER_CUTOFF"})
                continue
            record, reason = _find_f15(f15_root, key)
            if record is None:
                unknown_rows.append({"date": key[0], "stock_id": key[1],
                                     "quality_group": quality, "market_regime": market,
                                     "reason": reason})
                continue
            event = record.get("production_event_snapshot") or {}
            entry = _number(row.get("entry_price"))
            if entry is None or entry <= 0:
                unknown_rows.append({"date": key[0], "stock_id": key[1],
                                     "quality_group": quality, "market_regime": market,
                                     "reason": "ENTRY_PRICE_INVALID"})
                continue
            minutes, reason = _post_send_minutes(record, key, entry)
            if minutes is None:
                unknown_rows.append({"date": key[0], "stock_id": key[1],
                                     "quality_group": quality, "market_regime": market,
                                     "reason": reason})
                continue
            path, reason = _daily_path(connection, key[1], key[0], cutoff, as_of_days)
            if path is None:
                unknown_rows.append({"date": key[0], "stock_id": key[1],
                                     "quality_group": quality, "market_regime": market,
                                     "reason": reason})
                continue
            baseline, fixed = _build_policies(key[2])
            if baseline:
                policies = [baseline, *fixed]
            else:
                policies = fixed
            stock_name = event.get("stock_name") or (record.get("identity") or {}).get("stock_name") or key[1]
            for label, target_pct in policies:
                result = _walk_policy(key, quality, market, key[2], entry,
                                      path, minutes, target_pct, label, cutoff)
                if result["status"] != "OK":
                    unknown_rows.append({"date": key[0], "stock_id": key[1],
                                         "quality_group": quality, "market_regime": market,
                                         "reason": result.get("reason", "POLICY_EVALUATION_UNKNOWN")})
                    continue
                trades.append({**result, "stock_name": stock_name,
                               "market_regime_source": raw_market})
    finally:
        connection.close()

    # Ensure each valid signal has a complete, identical policy set; otherwise
    # exclude its partial policy results from every summary to preserve denominators.
    expected_policy_n = 8
    by_signal = defaultdict(list)
    for trade in trades:
        by_signal[(trade["date"], trade["stock_id"], trade["signal_class"], trade["recognition_time"])].append(trade)
    incomplete = {key for key, values in by_signal.items() if len(values) != expected_policy_n}
    if incomplete:
        trades = [trade for trade in trades if
                  (trade["date"], trade["stock_id"], trade["signal_class"], trade["recognition_time"])
                  not in incomplete]
        input_by_key = {_identity(row): row for row in signals}
        for key in incomplete:
            source = input_by_key.get(key, {})
            unknown_rows.append({
                "date": key[0], "stock_id": key[1],
                "quality_group": str(source.get("quality_group") or "UNKNOWN"),
                "market_regime": _market_bucket(market_sources.get(key, "UNKNOWN")),
                "reason": "POLICY_SET_INCOMPLETE_COMMON_DENOMINATOR"})

    summary_rows = []
    regime_order = ("BULL", "BEAR", "SIDEWAYS", "UNKNOWN")
    policy_order = ["ORIGINAL_GRADE_TARGET", *(f"FIXED_TP_{value}" for value in FIXED_TARGETS),
                    "NO_FIXED_TP"]
    cohort_counts = Counter((_market_bucket(market_sources[key]),
                             str(row.get("quality_group") or "UNKNOWN").upper())
                            for row, key in zip(signals, keys))
    valid_signal_meta = {(trade["date"], trade["stock_id"], trade["signal_class"],
                          trade["recognition_time"], trade["market_regime"],
                          trade["quality_group"]) for trade in trades}
    valid_counts = Counter((market, quality) for _, _, _, _, market, quality in valid_signal_meta)
    for regime in regime_order:
        regime_rows = [row for row in trades if row["market_regime"] == regime]
        for group in QUALITY_GROUPS:
            selected = regime_rows if group == "ALL" else [row for row in regime_rows if row["quality_group"] == group]
            input_n = sum(count for (market, quality), count in cohort_counts.items()
                          if market == regime and (group == "ALL" or quality == group))
            observed_n = sum(count for (market, quality), count in valid_counts.items()
                             if market == regime and (group == "ALL" or quality == group))
            for policy in policy_order:
                chunk = [row for row in selected if row["policy"] == policy]
                summary_rows.append({"market_regime": regime, "quality_group": group,
                                     "policy": policy, "input_cohort_n": input_n,
                                     "common_path_valid_n": observed_n,
                                     "data_unknown_n": input_n - observed_n,
                                     **_summary(chunk)})

    _write_csv(out / "quality_profit_target_v1_trades.csv", trades)
    _write_csv(out / "quality_profit_target_v1_summary.csv", summary_rows)
    _write_csv(out / "quality_profit_target_v1_unknown.csv", unknown_rows)
    result = {
        "status": "PASS" if not incomplete else "PARTIAL",
        "input_n": len(signals), "quality_group_counts": actual,
        "processed_signals_n": len({(r["date"], r["stock_id"], r["signal_class"], r["recognition_time"])
                                     for r in trades}),
        "input_path_unknown_n": len({(r.get("date"), r.get("stock_id"), r.get("reason")) for r in unknown_rows}),
        "common_observation_cutoff": cutoff,
        "comparison_period": "Each signal uses the same entry-to-cutoff price path for all policies; default cutoff is the latest TAIEX session strictly before the current Taipei date, or --as-of.",
        "market_regime_source": "input market_regime when present; otherwise original quality_v1 items[*].market ordered-paired to b_signal_research_v1.json; no market-state reclassification",
        "market_regime_raw_label_counts": dict(sorted(Counter(market_sources.values()).items())),
        "market_regime_bucket_counts": dict(sorted(Counter(_market_bucket(value)
                                                               for value in market_sources.values()).items())),
        "market_regime_source": "input market_regime when present; otherwise original quality_v1 items[*].market ordered-paired to b_signal_research_v1.json; no market-state reclassification",
        "entry": "saved mature sample entry_price; validated against first post-LINE-send F15 minute open",
        "defense": "completed daily close below 10MA (current close plus preceding nine completed daily closes) exits at next TAIEX session open",
        "simultaneous_open_rule": "If a pending 10MA defense exit and target gap occur at the same next-session open, exit at that open and count the target as hit.",
        "targets": {"fixed_pct": list(FIXED_TARGETS), "no_fixed_target": True,
                    "original_grade_baseline": BASELINE_TARGET_BY_CLASS},
        "fees": {"buy": BUY_FEE, "sell": SELL_FEE,
                 "same_day_tax": TAX_DAY, "normal_tax": TAX_NORMAL},
        "open_positions": "reported separately; comparison_net_return_pct marks them to common cutoff close with estimated normal exit costs; closed-only realized metrics are separate",
        "holding_days": "entry date counts as day 1, including same-day exits",
        "sqlite_mode": "mode=ro; PRAGMA query_only=ON",
        "outputs": {"trades_csv": str(out / "quality_profit_target_v1_trades.csv"),
                    "summary_csv": str(out / "quality_profit_target_v1_summary.csv"),
                    "unknown_csv": str(out / "quality_profit_target_v1_unknown.csv"),
                    "summary_json": str(out / "quality_profit_target_v1_summary.json")},
        "summary": summary_rows,
    }
    (out / "quality_profit_target_v1_summary.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"INPUT={len(signals)} GROUPS={json.dumps(actual, ensure_ascii=False)} "
          f"PROCESSED={result['processed_signals_n']} UNKNOWN={result['input_path_unknown_n']} CUTOFF={cutoff}")
    print("REGIME | GROUP | POLICY | N | CLOSED/OPEN | TP HIT/VALID | AVG NET OR MTM | WIN RATE | AVG DAYS | CAPITAL EFF %/DAY | AVG MAE")
    for item in summary_rows:
        if item["quality_group"] == "ALL":
            print(f"{item['market_regime']} | ALL | {item['policy']} | {item['n_signals']} | "
                  f"{item['n_closed']}/{item['n_open_or_pending']} | "
                  f"{item['target_hit_n']}/{item['target_hit_valid_n']} | "
                  f"{_fmt(item['comparison_net_return_mean_pct'])} | "
                  f"{_fmt(item['comparison_profit_rate'], '%')} | "
                  f"{_fmt(item['average_held_trading_days'])} | "
                  f"{_fmt(item['capital_efficiency_pct_per_position_day'])} | "
                  f"{_fmt(item['average_holding_mae_pct'], '%')}")
    print(f"outputs={out}; unresolved identities/reasons={out / 'quality_profit_target_v1_unknown.csv'}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default=str(DEFAULT_INPUT))
    parser.add_argument("--f15-root", default=str(DEFAULT_F15))
    parser.add_argument("--db-path", default=str(DEFAULT_DB))
    parser.add_argument("--calendar", default=str(DEFAULT_CALENDAR))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--market-json", default=str(DEFAULT_MARKET_JSON))
    parser.add_argument("--market-python", default=str(DEFAULT_MARKET_PY))
    parser.add_argument("--expected-total", type=int, default=EXPECTED_TOTAL)
    parser.add_argument("--as-of", default=None,
                        help="Optional completed TAIEX session date; default excludes the current Taipei date")
    args = parser.parse_args()
    try:
        run(args.input, args.f15_root, args.db_path, args.calendar, args.out,
            args.expected_total, as_of=args.as_of, market_json=args.market_json,
            market_python=args.market_python)
    except Exception as exc:
        raise SystemExit(f"STOP: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
