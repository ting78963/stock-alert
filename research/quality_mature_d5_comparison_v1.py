"""Single-factor study restricted to fully observed D5 signals.

Consumes indicator_rebuild.csv without recomputing its existing hit outcomes.
Reconstructs full D5 MAE and close return from post-send F15 minutes and the
read-only daily SQLite table. All output is written beneath /tmp.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import mean, median

ROOT = Path("/var/data/stock-alert")
OUT = Path("/tmp/quality_exploratory_v1")
DEFAULT_INPUT = OUT / "indicator_rebuild.csv"
DEFAULT_F15 = ROOT / "f15_eod" / "trajectory_v1"
DEFAULT_DB = ROOT / "shared_history_stage_v1.sqlite3"
DEFAULT_CALENDAR = ROOT / "market_data" / "taiex_daily.json"


def _float(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _minute(value):
    return str(value or "")[:5]


def _truth(value):
    return str(value).strip().lower() in {"true", "1", "yes"}


def _key(row):
    return (str(row.get("date", ""))[:10], str(row.get("stock_id", "")).zfill(4),
            str(row.get("signal_type", "")).upper(), _minute(row.get("recognition_time")))


def _record_key(record):
    identity = record.get("identity") or {}
    return (str(identity.get("date", ""))[:10], str(identity.get("stock_id", "")).zfill(4),
            str(identity.get("signal_class", "")).upper(), _minute(identity.get("recognition_time")))


def _read_calendar(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = data.get("rows") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("TAIEX calendar rows missing")
    days = sorted({str(row.get("date", row.get("day", row.get("trade_date", ""))))[:10]
                   for row in rows if isinstance(row, dict)})
    days = [day for day in days if len(day) == 10]
    if not days:
        raise RuntimeError("TAIEX calendar has no valid days")
    return days


def _connect_readonly(path):
    path = Path(path)
    if not path.is_file():
        raise RuntimeError(f"missing SQLite database: {path}")
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _find_record(root, key):
    day, sid, signal_type, _ = key
    day_dir = Path(root) / day
    if not day_dir.is_dir():
        return None, "F15_DAY_DIRECTORY_MISSING"
    matches = []
    for path in day_dir.glob(f"{sid}_{signal_type}_*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        event = record.get("production_event_snapshot") or {}
        if _record_key(record) == key and event.get("line_sent") is True:
            matches.append(record)
    if len(matches) != 1:
        return None, "F15_IDENTITY_MISSING_OR_AMBIGUOUS"
    return matches[0], None


def _send_minute(event):
    value = event.get("line_sent_at_utc") or event.get("line_sent_at")
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        from zoneinfo import ZoneInfo
        return parsed.astimezone(ZoneInfo("Asia/Taipei")).strftime("%H:%M")
    except (TypeError, ValueError):
        return None


def _valid_ohlc(row):
    values = [_float(row.get(name)) for name in ("open", "high", "low", "close")]
    if any(value is None or value <= 0 for value in values):
        return None
    op, high, low, close = values
    if high < max(op, close) or low > min(op, close):
        return None
    return {"open": op, "high": high, "low": low, "close": close}


def _pressure_class(row):
    """Longest not-yet-cleared MA; equality counts as not above."""
    for period in (100, 20, 10, 5):
        position = str(row.get(f"price_vs_ma{period}") or "UNKNOWN").upper()
        if position == "UNKNOWN":
            return "UNKNOWN"
        if position != "ABOVE":
            return f"{period}MA_PRESSURE"
    return "NO_MA_PRESSURE"


def _full_d5_path(row, record, connection, calendar):
    day, symbol, _, _ = _key(row)
    future_days = [value for value in calendar if value > day][:5]
    if len(future_days) != 5:
        return {"status": "UNKNOWN", "reason": "D5_MARKET_CALENDAR_NOT_MATURE"}

    event = record.get("production_event_snapshot") or {}
    sent_minute = _send_minute(event)
    entry = _float(row.get("entry_price"))
    if sent_minute is None or entry is None or entry <= 0:
        return {"status": "UNKNOWN", "reason": "ENTRY_PRICE_OR_SEND_TIME_MISSING"}
    raw_minutes = record.get("trajectory_raw_1m") or []
    post_send = sorted((bar for bar in raw_minutes
                        if str(bar.get("date", day))[:10] == day
                        and _minute(bar.get("minute")) > sent_minute),
                       key=lambda bar: _minute(bar.get("minute")))
    if not post_send:
        return {"status": "UNKNOWN", "reason": "NO_POST_SEND_MINUTE_BARS"}
    first_open = _float(post_send[0].get("open"))
    if first_open is None or not math.isclose(first_open, entry, rel_tol=1e-8, abs_tol=1e-6):
        return {"status": "UNKNOWN", "reason": "ENTRY_OPEN_MISMATCH"}

    minute_lows = [_float(bar.get("low")) for bar in post_send]
    if any(value is None or value <= 0 for value in minute_lows):
        return {"status": "UNKNOWN", "reason": "INVALID_POST_SEND_MINUTE_LOW"}

    placeholders = ",".join("?" for _ in future_days)
    fetched = connection.execute(
        "SELECT day,open,high,low,close FROM daily_ohlcv "
        f"WHERE symbol=? AND day IN ({placeholders}) ORDER BY day",
        (symbol, *future_days),
    ).fetchall()
    by_day = {}
    for values in fetched:
        candle = _valid_ohlc(dict(zip(("day", "open", "high", "low", "close"), values)))
        if candle is None:
            return {"status": "UNKNOWN", "reason": "INVALID_DAILY_OHLC"}
        by_day[str(values[0])[:10]] = candle
    if any(value not in by_day for value in future_days):
        return {"status": "UNKNOWN", "reason": "MISSING_D5_DAILY_BAR"}

    lows = minute_lows + [by_day[value]["low"] for value in future_days]
    mae = (min(lows) / entry - 1) * 100
    close_return = (by_day[future_days[-1]]["close"] / entry - 1) * 100
    threshold_tolerance = 1e-9
    return {"status": "OK", "reason": None, "d5_day": future_days[-1],
            "d5_full_mae_pct": mae, "d5_close_return_pct": close_return,
            "d5_fell_5pct": mae <= -5.0 + threshold_tolerance,
            "d5_fell_10pct": mae <= -10.0 + threshold_tolerance}


def _metric(row, prefix, suffix):
    return _float(row.get(f"{prefix}_{suffix}"))


def _summarize(rows):
    n = len(rows)
    out = {"n_signals": n}
    for prefix, label in (("hit_10pct_d3", "d3_10pct"), ("hit_20pct_d5", "d5_20pct")):
        statuses = [str(row.get(f"{prefix}_status") or "UNKNOWN").upper() for row in rows]
        valid = sum(value in {"HIT", "NOT_HIT"} for value in statuses)
        hits = sum(value == "HIT" for value in statuses)
        days = [_metric(row, prefix, "days_after_signal") for row, status in zip(rows, statuses)
                if status == "HIT"]
        days = [value for value in days if value is not None]
        out[f"{label}_hits"] = hits
        out[f"{label}_valid_n"] = valid
        out[f"{label}_rate"] = hits / valid if valid else None
        out[f"{label}_unknown_n"] = sum(value == "UNKNOWN" for value in statuses)
        out[f"{label}_censored_n"] = sum(value == "CENSORED" for value in statuses)
        out[f"{label}_hit_days_median"] = median(days) if days else None
        out[f"{label}_hit_days_n"] = len(days)

    mae = [_float(row.get("d5_full_mae_pct")) for row in rows]
    mae = [value for value in mae if value is not None]
    close_returns = [_float(row.get("d5_close_return_pct")) for row in rows]
    close_returns = [value for value in close_returns if value is not None]
    out["d5_path_valid_n"] = len(mae)
    out["d5_full_mae_mean_pct"] = mean(mae) if mae else None
    out["d5_full_mae_median_pct"] = median(mae) if mae else None
    out["fell_5pct_n"] = sum(bool(row.get("d5_fell_5pct")) for row in rows)
    out["fell_5pct_rate"] = out["fell_5pct_n"] / len(mae) if mae else None
    out["fell_10pct_n"] = sum(bool(row.get("d5_fell_10pct")) for row in rows)
    out["fell_10pct_rate"] = out["fell_10pct_n"] / len(mae) if mae else None
    out["d5_close_valid_n"] = len(close_returns)
    out["d5_close_return_mean_pct"] = mean(close_returns) if close_returns else None
    out["d5_close_return_median_pct"] = median(close_returns) if close_returns else None
    return out


FEATURES = {
    "price_vs_ma5": ("price_vs_ma5", ("ABOVE", "EQUAL", "BELOW", "UNKNOWN")),
    "price_vs_ma10": ("price_vs_ma10", ("ABOVE", "EQUAL", "BELOW", "UNKNOWN")),
    "price_vs_ma20": ("price_vs_ma20", ("ABOVE", "EQUAL", "BELOW", "UNKNOWN")),
    "price_vs_ma100": ("price_vs_ma100", ("ABOVE", "EQUAL", "BELOW", "UNKNOWN")),
    "osc_sign": ("osc_sign", ("POSITIVE", "NEGATIVE", "ZERO", "UNKNOWN")),
    "osc_trend": ("osc_trend", ("RISING", "FALLING", "FLAT", "UNKNOWN")),
    "weekly_kd": ("weekly_kd", ("golden_cross", "prepare", "NO_CROSS", "UNKNOWN")),
    "ma_cross_day_1_5": ("ma_cross_day_1_5",
                         ("DAY_1", "DAY_2", "DAY_3", "DAY_4", "DAY_5",
                          "NO_CROSS_1_TO_5", "UNKNOWN")),
}


def _group_stats(rows):
    result = [{"dimension": "ALL", "category": "ALL", **_summarize(rows)}]
    definitions = dict(FEATURES)
    definitions["ma_pressure_group"] = ("ma_pressure_group", (
        "NO_MA_PRESSURE", "5MA_PRESSURE", "10MA_PRESSURE", "20MA_PRESSURE",
        "100MA_PRESSURE", "UNKNOWN"))
    for dimension, (field, categories) in definitions.items():
        for category in categories:
            group = [row for row in rows if str(row.get(field) or "UNKNOWN") == category]
            result.append({"dimension": dimension, "category": category, **_summarize(group)})
    return result


def _write_csv(path, rows):
    fields = sorted({key for row in rows for key in row})
    with Path(path).open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _fmt_rate(hits, valid, rate, unknown, censored):
    rate_text = f"{rate:.1%}" if rate is not None else "n/a"
    return f"{hits}/{valid} {rate_text} U{unknown}/C{censored}"


def _fmt_num(value):
    return f"{value:.2f}" if value is not None else "n/a"


def _fmt_median(value, count):
    return f"{_fmt_num(value)}(n={count})"


def run(input_csv=DEFAULT_INPUT, f15_root=DEFAULT_F15, db_path=DEFAULT_DB,
        calendar_path=DEFAULT_CALENDAR, out=OUT / "mature_d5", expected_count=609):
    input_csv, f15_root, db_path, calendar_path, out = map(
        Path, (input_csv, f15_root, db_path, calendar_path, out))
    for path in (input_csv, f15_root, db_path, calendar_path):
        if not path.exists():
            raise RuntimeError(f"STOP_MISSING_SOURCE {path}")
    with input_csv.open(newline="", encoding="utf-8-sig") as handle:
        source_rows = list(csv.DictReader(handle))
    if expected_count is not None and len(source_rows) != expected_count:
        raise RuntimeError(f"STOP_INPUT_COUNT expected={expected_count} actual={len(source_rows)}")
    keys = [_key(row) for row in source_rows]
    if any(not all(key) for key in keys) or len(keys) != len(set(keys)):
        raise RuntimeError("STOP_INVALID_OR_DUPLICATE_IDENTITY")

    calendar = _read_calendar(calendar_path)
    out.mkdir(parents=True, exist_ok=True)
    connection = _connect_readonly(db_path)
    included, immature_n, unknown_reasons = [], 0, defaultdict(int)
    try:
        for row, key in zip(source_rows, keys):
            # A hit does not mature the sample early; the complete D5 horizon is required.
            if not _truth(row.get("hit_20pct_d5_complete")):
                immature_n += 1
                continue
            record, reason = _find_record(f15_root, key)
            if record is None:
                unknown_reasons[reason] += 1
                continue
            path = _full_d5_path(row, record, connection, calendar)
            if path["status"] != "OK":
                unknown_reasons[path["reason"]] += 1
                continue
            enriched = {**row, **path, "ma_pressure_group": _pressure_class(row)}
            # Keep the original outcome statuses and values as sourced from the input CSV.
            included.append(enriched)
    finally:
        connection.close()

    stats = _group_stats(included)
    _write_csv(out / "mature_d5_signals.csv", included)
    _write_csv(out / "mature_d5_summary.csv", stats)
    summary = {
        "status": "PASS", "input_signals": len(source_rows),
        "d5_mature_complete_flag_n": len(source_rows) - immature_n,
        "immature_or_incomplete_excluded_n": immature_n,
        "fully_revalidated_included_n": len(included),
        "excluded_unknown_reason_counts": dict(sorted(unknown_reasons.items())),
        "outcomes_recomputed": False,
        "target_hit_status_source": "indicator_rebuild.csv copied unchanged",
        "d5_risk_definition": "lowest post-send D0 1m low plus next five TAIEX-session daily lows, relative to saved first post-send minute open",
        "d5_close_return_definition": "fifth following TAIEX-session daily close relative to saved entry price",
        "ma_pressure_definition": "highest-period MA not ABOVE; equality is pressure; an unknown higher-period MA yields UNKNOWN",
        "groups": stats,
        "outputs": {"signals": str(out / "mature_d5_signals.csv"),
                    "summary_csv": str(out / "mature_d5_summary.csv"),
                    "summary_json": str(out / "mature_d5_summary.json")},
    }
    (out / "mature_d5_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"INPUT={len(source_rows)} | D5 complete flag={summary['d5_mature_complete_flag_n']} | "
          f"included after F15/daily verification={len(included)} | "
          f"immature/incomplete excluded={immature_n} | data UNKNOWN excluded={sum(unknown_reasons.values())}")
    print("GROUP | CATEGORY | N | D3 +10 hit/valid | D5 +20 hit/valid | D3/D5 median hit days | D5 MAE mean/median % | fell -5/-10% | D5 close mean/median %")
    for item in stats:
        d3 = _fmt_rate(item["d3_10pct_hits"], item["d3_10pct_valid_n"], item["d3_10pct_rate"],
                       item["d3_10pct_unknown_n"], item["d3_10pct_censored_n"])
        d5 = _fmt_rate(item["d5_20pct_hits"], item["d5_20pct_valid_n"], item["d5_20pct_rate"],
                       item["d5_20pct_unknown_n"], item["d5_20pct_censored_n"])
        fell5_rate = _fmt_num(item["fell_5pct_rate"])
        fell10_rate = _fmt_num(item["fell_10pct_rate"])
        print(f"{item['dimension']} | {item['category']} | {item['n_signals']} | {d3} | {d5} | "
              f"{_fmt_median(item['d3_10pct_hit_days_median'], item['d3_10pct_hit_days_n'])}/"
              f"{_fmt_median(item['d5_20pct_hit_days_median'], item['d5_20pct_hit_days_n'])} | "
              f"{_fmt_num(item['d5_full_mae_mean_pct'])}/{_fmt_num(item['d5_full_mae_median_pct'])} (n={item['d5_path_valid_n']}) | "
              f"{item['fell_5pct_n']}/{item['d5_path_valid_n']} {fell5_rate}; "
              f"{item['fell_10pct_n']}/{item['d5_path_valid_n']} {fell10_rate} | "
              f"{_fmt_num(item['d5_close_return_mean_pct'])}/{_fmt_num(item['d5_close_return_median_pct'])}")
    print(f"outputs={out}; original hit/outcome columns retained")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default=str(DEFAULT_INPUT))
    parser.add_argument("--f15-root", default=str(DEFAULT_F15))
    parser.add_argument("--db-path", default=str(DEFAULT_DB))
    parser.add_argument("--calendar", default=str(DEFAULT_CALENDAR))
    parser.add_argument("--out", default=str(OUT / "mature_d5"))
    parser.add_argument("--expected-count", type=int, default=609)
    args = parser.parse_args()
    try:
        run(args.input, args.f15_root, args.db_path, args.calendar,
            args.out, args.expected_count)
    except Exception as exc:
        raise SystemExit(f"STOP: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()

