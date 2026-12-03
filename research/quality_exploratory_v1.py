"""Read-only exploratory outcomes for delivered non-VCP F15 signals.

Render Worker Shell:
    python /tmp/quality_exploratory_v1.py

Inputs are the existing F15 trajectory archive, shared_history_stage_v1.sqlite3,
and taiex_daily.json. Results are written only under /tmp. No API or LINE calls.
"""
from __future__ import annotations

import csv
import json
import math
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

ROOT = Path("/var/data/stock-alert")
F15_ROOT = ROOT / "f15_eod" / "trajectory_v1"
DB_PATH = ROOT / "shared_history_stage_v1.sqlite3"
TAIEX_PATH = ROOT / "market_data" / "taiex_daily.json"
OUT = Path("/tmp/quality_exploratory_v1")
TPE = ZoneInfo("Asia/Taipei")
LIMIT_UP_PROXY = 9.5
TARGETS = (("hit_10pct_d3", 0.10, 3), ("hit_20pct_d5", 0.20, 5))


def _float(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _day(value):
    return str(value or "")[:10]


def _minute(value):
    return str(value or "")[:5]


def _identity(record):
    ident = record.get("identity") or {}
    return (_day(ident.get("date")), str(ident.get("stock_id", "")).zfill(4),
            str(ident.get("signal_class", "")).upper(), _minute(ident.get("recognition_time")))


def _read_calendar(path=TAIEX_PATH):
    obj = json.loads(path.read_text(encoding="utf-8"))
    rows = obj.get("rows") if isinstance(obj, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("TAIEX calendar rows missing")
    days = sorted({_day(row.get("date", row.get("day", row.get("trade_date"))))
                   for row in rows if isinstance(row, dict)
                   and _day(row.get("date", row.get("day", row.get("trade_date"))))})
    if not days:
        raise RuntimeError("TAIEX calendar has no usable dates")
    return days


def _connect(path=DB_PATH):
    if not path.is_file():
        raise RuntimeError(f"missing SQLite database: {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


def _stock_daily(conn, symbol, signal_day, through_day):
    prior = conn.execute(
        "SELECT day,open,high,low,close FROM daily_ohlcv "
        "WHERE symbol=? AND day<? ORDER BY day DESC LIMIT 1",
        (symbol, signal_day),
    ).fetchone()
    rows = conn.execute(
        "SELECT day,open,high,low,close FROM daily_ohlcv "
        "WHERE symbol=? AND day>=? AND day<=? ORDER BY day",
        (symbol, signal_day, through_day),
    ).fetchall()
    def convert(row):
        values = [_float(value) for value in row[1:]]
        if any(value is None or value <= 0 for value in values):
            return None
        day, op, hi, lo, close = row[0], *values
        if hi < max(op, close) or lo > min(op, close):
            return None
        return {"date": _day(day), "open": op, "high": hi, "low": lo, "close": close}
    return (convert(prior) if prior else None), [convert(row) for row in rows]


def _send_minute(event):
    raw = event.get("line_sent_at_utc") or event.get("line_sent_at")
    if not raw:
        return None
    try:
        stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        return stamp.astimezone(TPE).strftime("%H:%M")
    except (ValueError, TypeError):
        return None


def _entry_bars(record, event):
    sent_minute = _send_minute(event)
    if sent_minute is None:
        return None, None, "LINE_SENT_TIME_MISSING_OR_INVALID"
    bars = record.get("trajectory_raw_1m") or []
    later = sorted((bar for bar in bars if _minute(bar.get("minute")) > sent_minute),
                   key=lambda bar: _minute(bar.get("minute")))
    if not later:
        return None, None, "NO_MINUTE_AFTER_LINE_SEND"
    entry = _float(later[0].get("open"))
    if entry is None or entry <= 0:
        return None, None, "INVALID_ENTRY_OPEN"
    return entry, later, None


def _target_path(entry, entry_bars, future_daily, horizon, calendar, signal_day, as_of_day, pct):
    """Use D0 post-entry minute bars plus D1..Dn daily bars, matching quality_backtest Dn."""
    future_days = [day for day in calendar if signal_day < day][:horizon]
    mature = len(future_days) == horizon and future_days[-1] <= as_of_day if future_days else False
    observed_sessions = []
    if entry_bars:
        observed_sessions.append((signal_day, entry_bars, "minute"))
    by_day = {row["date"]: row for row in future_daily if row is not None}
    missing_market_sessions = [day for day in future_days if day not in by_day]
    for day in future_days:
        row = by_day.get(day)
        if row:
            observed_sessions.append((day, [row], "daily"))

    target = entry * (1 + pct)
    target_tol = max(1e-9, abs(target) * 1e-12)
    running_low = None
    adverse_before = None
    trigger_low = None
    hit_day = None
    hit_offset = None
    uncertain = False
    for day, bars, granularity in observed_sessions:
        for bar in bars:
            op = _float(bar.get("open"))
            hi = _float(bar.get("high"))
            lo = _float(bar.get("low"))
            if None in (op, hi, lo):
                return {"status": "UNKNOWN", "reason": "INVALID_OHLC",
                        "complete": False, "mature": mature}
            if op >= target - target_tol:
                hit_day = day
                hit_offset = 0 if day == signal_day else future_days.index(day) + 1
                adverse_before = ((running_low / entry - 1) * 100) if running_low else 0.0
                trigger_low = (lo / entry - 1) * 100
                break
            if hi >= target - target_tol:
                hit_day = day
                hit_offset = 0 if day == signal_day else future_days.index(day) + 1
                adverse_before = ((running_low / entry - 1) * 100) if running_low else 0.0
                trigger_low = (lo / entry - 1) * 100
                uncertain = lo < target - target_tol
                break
            running_low = lo if running_low is None else min(running_low, lo)
        if hit_day:
            break

    observed_low = running_low
    if hit_day is not None:
        result_status = "HIT"
        max_adverse = adverse_before
    else:
        result_status = "NOT_HIT" if mature and not missing_market_sessions else "CENSORED"
        max_adverse = ((observed_low / entry - 1) * 100) if observed_low else None
    if missing_market_sessions and mature:
        result_status = "UNKNOWN"
    return {"status": result_status, "reason": "MISSING_STOCK_DAILY_BAR" if missing_market_sessions else None,
            "complete": mature and not missing_market_sessions, "mature": mature,
            "hit_date": hit_day, "days_after_signal": hit_offset,
            "max_adverse_before_hit_pct": max_adverse if hit_day else None,
            "max_adverse_window_pct": max_adverse if not hit_day else None,
            "trigger_bar_low_pct": trigger_low, "hit_order_uncertain": uncertain,
            "missing_market_sessions": missing_market_sessions}


def _near_limit_proxy(prior, daily_rows, signal_day, calendar, as_of_day,
                      entry=None, entry_bars=None):
    next_days = [day for day in calendar if day > signal_day]
    if not next_days or next_days[0] > as_of_day:
        return {"status": "CENSORED", "reason": "NEXT_MARKET_SESSION_NOT_MATURE"}
    signal_row = next((row for row in daily_rows if row and row["date"] == signal_day), None)
    next_row = next((row for row in daily_rows if row and row["date"] == next_days[0]), None)
    if not prior or not signal_row or not next_row:
        return {"status": "UNKNOWN", "reason": "DAILY_CLOSE_OR_PRIOR_CLOSE_MISSING"}
    signal_pct = (signal_row["close"] / prior["close"] - 1) * 100
    next_pct = (next_row["close"] / signal_row["close"] - 1) * 100
    hit = (signal_pct >= LIMIT_UP_PROXY - 1e-10
           and next_pct >= LIMIT_UP_PROXY - 1e-10)
    risk_lows = [_float(bar.get("low")) for bar in (entry_bars or [])]
    risk_lows.append(next_row["low"])
    risk_lows = [value for value in risk_lows if value is not None and value > 0]
    return {"status": "HIT" if hit else "NOT_HIT", "reason": None,
            "days_after_signal": 1,
            "hit_date": next_days[0] if hit else None,
            "signal_day_close_gain_pct": signal_pct, "next_day_close_gain_pct": next_pct,
            "max_adverse_before_proxy_pct": (min(risk_lows) / entry - 1) * 100
                if entry and risk_lows else None,
            "proxy_definition": "both consecutive daily close gains >= 9.5%; not verified exchange limit price"}


def _features(record, event):
    indicators = event.get("line_indicator_snapshot_v1") or {}
    quality = event.get("line_quality_assessment_v1") or {}
    quality_inputs = quality.get("inputs") or {}
    return {
        "ma_cross_day": indicators.get("ma_cross_day"),
        "ma_prepare": indicators.get("ma_prepare"),
        "ma20_first_above": indicators.get("ma20_first_above"),
        "strong_buy": indicators.get("strong_buy"),
        "ma100_pressure": quality_inputs.get("daily_100ma_pressure"),
        "weekly20_pressure": quality_inputs.get("weekly_20ma_pressure"),
        "osc": indicators.get("osc", quality_inputs.get("osc")),
        "osc_delta": indicators.get("osc_delta", quality_inputs.get("osc_delta")),
        "weekly_kd": indicators.get("weekly_kd"),
    }


def _iter_f15(root=F15_ROOT):
    seen = set()
    for day_dir in sorted(root.iterdir()):
        if not day_dir.is_dir():
            continue
        for path in sorted(day_dir.glob("*.json")):
            if path.name == "manifest.json":
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                yield {"_invalid_path": str(path)}
                continue
            key = _identity(record)
            if (not key[0] or not key[1] or key[2] not in {"P1", "A", "B", "C"}
                    or not key[3] or key in seen):
                continue
            seen.add(key)
            event = record.get("production_event_snapshot") or {}
            if event.get("line_sent") is not True:
                continue
            yield record


def _write_csv(path, rows):
    rows = list(rows)
    fields = sorted({key for row in rows for key in row})
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _summary(outcomes, members, cohort):
    selected = [row for row in outcomes if members(row)]
    result = {"cohort": cohort, "n_signals": len(selected)}
    for field in ("near_limit_2day_proxy", "hit_10pct_d3", "hit_20pct_d5"):
        statuses = [row[field]["status"] for row in selected]
        known = sum(status in {"HIT", "NOT_HIT"} for status in statuses)
        hits = sum(status == "HIT" for status in statuses)
        result[field] = {"hits": hits, "known_n": known,
                         "rate": hits / known if known else None,
                         "unknown_n": sum(status == "UNKNOWN" for status in statuses),
                         "censored_n": sum(status == "CENSORED" for status in statuses)}
    return result


def run(f15_root=F15_ROOT, db_path=DB_PATH, taiex_path=TAIEX_PATH, out=OUT):
    for path in (f15_root, db_path, taiex_path):
        if not path.exists():
            raise RuntimeError(f"STOP_MISSING_SOURCE {path}")
    out.mkdir(parents=True, exist_ok=True)
    calendar = _read_calendar(taiex_path)
    as_of_day = calendar[-1]
    conn = _connect(db_path)
    outcomes, invalid_f15 = [], 0
    try:
        for record in _iter_f15(f15_root):
            if "_invalid_path" in record:
                invalid_f15 += 1
                continue
            day, sid, signal_class, recognition_time = _identity(record)
            if signal_class == "VCP":
                continue
            event = record.get("production_event_snapshot") or {}
            entry, entry_bars, entry_error = _entry_bars(record, event)
            after = [d for d in calendar if d > day]
            max_needed = after[4] if len(after) >= 5 else (after[-1] if after else day)
            prior, daily_rows = _stock_daily(conn, sid, day, max_needed)
            daily = {row["date"]: row for row in daily_rows if row}
            feature = _features(record, event)
            row = {"date": day, "stock_id": sid,
                   "stock_name": str((record.get("identity") or {}).get("stock_name") or event.get("stock_name") or sid),
                   "signal_type": signal_class, "recognition_time": recognition_time,
                   "recognition_gain_pct": (record.get("causal_anchor") or {}).get("recognition_gain_pct"),
                   "source": event.get("source", event.get("recognition_source")),
                   **feature, "entry_minute": None, "entry_price": None,
                   "entry_status": "OK" if entry_error is None else "UNKNOWN",
                   "entry_reason": entry_error}
            if entry is not None:
                row["entry_minute"] = _minute(entry_bars[0].get("minute"))
                row["entry_price"] = entry
                row["hit_10pct_d3"] = _target_path(entry, entry_bars, daily_rows, 3,
                                                     calendar, day, as_of_day, 0.10)
                row["hit_20pct_d5"] = _target_path(entry, entry_bars, daily_rows, 5,
                                                     calendar, day, as_of_day, 0.20)
            else:
                row["hit_10pct_d3"] = {"status": "UNKNOWN", "reason": entry_error}
                row["hit_20pct_d5"] = {"status": "UNKNOWN", "reason": entry_error}
            proxy = _near_limit_proxy(prior, daily_rows, day, calendar, as_of_day,
                                      entry=entry, entry_bars=entry_bars)
            row["near_limit_2day_proxy"] = proxy
            row["near_limit_proxy_label"] = "代理指標：訊號日及次一市場交易日收盤漲幅皆 >= 9.5%，非實際漲停判定"
            outcomes.append(row)
    finally:
        conn.close()
    if not outcomes:
        raise RuntimeError("STOP_NO_VALID_NON_VCP_F15_SIGNALS")

    flattened, cohorts = [], []
    for row in outcomes:
        flat = {key: value for key, value in row.items()
                if key not in {"hit_10pct_d3", "hit_20pct_d5", "near_limit_2day_proxy"}}
        for name in ("hit_10pct_d3", "hit_20pct_d5", "near_limit_2day_proxy"):
            for key, value in row[name].items():
                flat[f"{name}_{key}"] = value
        flattened.append(flat)
    cohorts.extend([
        _summary(outcomes, lambda _: True, "ALL_VALID_NON_VCP"),
        _summary(outcomes, lambda r: r["near_limit_2day_proxy"]["status"] == "HIT", "NEAR_LIMIT_2DAY_PROXY"),
        _summary(outcomes, lambda r: r["hit_10pct_d3"]["status"] == "HIT", "HIT_10PCT_WITHIN_D3"),
        _summary(outcomes, lambda r: r["hit_20pct_d5"]["status"] == "HIT", "HIT_20PCT_WITHIN_D5"),
    ])
    _write_csv(out / "all_valid_signals.csv", flattened)
    selected = [row for row in outcomes if any(
        row[key]["status"] == "HIT" for key in
        ("near_limit_2day_proxy", "hit_10pct_d3", "hit_20pct_d5"))]
    selected_rows = []
    for row in selected:
        for cohort, field in (("NEAR_LIMIT_2DAY_PROXY", "near_limit_2day_proxy"),
                              ("HIT_10PCT_WITHIN_D3", "hit_10pct_d3"),
                              ("HIT_20PCT_WITHIN_D5", "hit_20pct_d5")):
            measure = row[field]
            if measure["status"] == "HIT":
                selected_rows.append({"cohort": cohort, **{k: v for k, v in row.items()
                    if k not in {"near_limit_2day_proxy", "hit_10pct_d3", "hit_20pct_d5"}},
                    "hit_date": measure.get("hit_date"),
                    "days_after_signal": measure.get("days_after_signal"),
                    "max_adverse_before_hit_pct": measure.get(
                        "max_adverse_before_hit_pct", measure.get("max_adverse_before_proxy_pct")),
                    "trigger_bar_low_pct": measure.get("trigger_bar_low_pct"),
                    "hit_order_uncertain": measure.get("hit_order_uncertain"),
                    "proxy_details": json.dumps(row["near_limit_2day_proxy"], ensure_ascii=False)
                        if cohort == "NEAR_LIMIT_2DAY_PROXY" else ""})
    _write_csv(out / "qualifying_signals.csv", selected_rows)
    summary = {"status": "PASS", "as_of_market_day": as_of_day,
               "valid_non_vcp_signals": len(outcomes), "invalid_f15_files": invalid_f15,
               "limit_up_classification": "not performed; near-limit 9.5% two-day proxy only",
               "entry_definition": "first F15 minute strictly after LINE sent minute; use that minute open",
               "horizon_definition": "entry-date post-send minute bars (D0) plus next 3/5 TAIEX sessions, matching quality_backtest_v1 Dn convention",
               "incomplete_horizons": "CENSORED, not failures",
               "valid_population": "unique F15 trajectory identities with line_sent=true and signal class P1/A/B/C; VCP excluded",
               "risk_definition": "pre-target adverse uses lows from bars before target-touch bar; target bar low reported separately when order is ambiguous",
               "cohorts": cohorts,
               "outputs": str(out)}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("COHORT | N | near-limit proxy hits/known | +10% D3 hits/known | +20% D5 hits/known | unknown/censored")
    for item in cohorts:
        values = [item[k] for k in ("near_limit_2day_proxy", "hit_10pct_d3", "hit_20pct_d5")]
        print(f"{item['cohort']} | {item['n_signals']} | " + " | ".join(
            f"{v['hits']}/{v['known_n']} ({v['rate']:.1%})" if v["known_n"] else f"{v['hits']}/{v['known_n']} (n/a)"
            for v in values) + " | " + "/".join(
                f"{v['unknown_n']}/{v['censored_n']}" for v in values))
    print(f"outputs={out}; qualifying signal rows={len(selected_rows)}; invalid F15 files={invalid_f15}")
    return summary


if __name__ == "__main__":
    try:
        run()
    except Exception as exc:
        raise SystemExit(f"STOP: {type(exc).__name__}: {exc}")

