"""Single-factor review of NOT_FOUR signals in the mature D5 cohort.

Quality labels and all existing performance outcomes are consumed unchanged
from quality_advantage_mature_d5_signals.csv. Only D5 MFE is reconstructed
when the input does not provide an explicitly matching MFE policy.
"""
from __future__ import annotations

import argparse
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
BASE = Path("/tmp/quality_exploratory_v1")
DEFAULT_INPUT = BASE / "quality_advantage_mature_d5_v1" / "quality_advantage_mature_d5_signals.csv"
DEFAULT_F15 = ROOT / "f15_eod" / "trajectory_v1"
DEFAULT_DB = ROOT / "shared_history_stage_v1.sqlite3"
DEFAULT_CALENDAR = ROOT / "market_data" / "taiex_daily.json"
OUT = BASE / "quality_not_four_feature_review_v1"
EXPECTED_COUNTS = {"NOT_FOUR": 344, "PURE_FOUR": 166, "SIX": 4, "UNKNOWN": 4}
EXPECTED_TOTAL = sum(EXPECTED_COUNTS.values())
MFE_POLICY = "post-send D0 1m highs plus next five TAIEX-session daily highs, relative to saved entry price"
PRESSURE_GROUPS = ("NO_MA_PRESSURE", "5MA_PRESSURE", "10MA_PRESSURE",
                   "20MA_PRESSURE", "100MA_PRESSURE", "UNKNOWN")
FEATURES = {
    "price_vs_ma5": ("price_vs_ma5", ("ABOVE", "EQUAL", "BELOW", "UNKNOWN")),
    "price_vs_ma10": ("price_vs_ma10", ("ABOVE", "EQUAL", "BELOW", "UNKNOWN")),
    "price_vs_ma20": ("price_vs_ma20", ("ABOVE", "EQUAL", "BELOW", "UNKNOWN")),
    "price_vs_ma100": ("price_vs_ma100", ("ABOVE", "EQUAL", "BELOW", "UNKNOWN")),
    "ma_pressure_group": ("ma_pressure_group", PRESSURE_GROUPS),
    "osc_sign": ("osc_sign", ("POSITIVE", "NEGATIVE", "ZERO", "UNKNOWN")),
    "osc_trend": ("osc_trend", ("RISING", "FALLING", "FLAT", "UNKNOWN")),
    "weekly_kd": ("weekly_kd", ("golden_cross", "prepare", "NO_CROSS", "UNKNOWN")),
    "ma_cross_day_1_5": ("ma_cross_day_1_5", (
        "DAY_1", "DAY_2", "DAY_3", "DAY_4", "DAY_5", "NO_CROSS_1_TO_5", "UNKNOWN")),
}


def _float(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _bool(value):
    return str(value).strip().lower() in {"true", "1", "yes"}


def _minute(value):
    return str(value or "")[:5]


def _key(row):
    return (str(row.get("date", ""))[:10], str(row.get("stock_id", "")).zfill(4),
            str(row.get("signal_type", "")).upper(), _minute(row.get("recognition_time")))


def _record_key(record):
    ident = record.get("identity") or {}
    return (str(ident.get("date", ""))[:10], str(ident.get("stock_id", "")).zfill(4),
            str(ident.get("signal_class", "")).upper(), _minute(ident.get("recognition_time")))


def _read_calendar(path):
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = value.get("rows") if isinstance(value, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError("TAIEX_CALENDAR_ROWS_MISSING")
    days = sorted({str(r.get("date", r.get("day", r.get("trade_date", ""))))[:10]
                   for r in rows if isinstance(r, dict)})
    days = [day for day in days if len(day) == 10]
    if not days:
        raise RuntimeError("TAIEX_CALENDAR_EMPTY")
    return days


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
    matches = []
    for path in folder.glob(f"{symbol}_{signal_class}_*.json"):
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
        return parsed.astimezone(ZoneInfo("Asia/Taipei")).strftime("%H:%M")
    except (TypeError, ValueError):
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


def _d5_mfe(row, record, conn, calendar):
    day, symbol, _, _ = _key(row)
    entry = _float(row.get("entry_price"))
    if entry is None or entry <= 0:
        return None, "ENTRY_PRICE_INVALID"
    future_days = [d for d in calendar if d > day][:5]
    if len(future_days) != 5:
        return None, "D5_CALENDAR_NOT_MATURE"

    event = record.get("production_event_snapshot") or {}
    sent_minute = _send_minute(event)
    if sent_minute is None:
        return None, "LINE_SENT_TIME_MISSING"
    bars = record.get("trajectory_raw_1m")
    if not isinstance(bars, list):
        return None, "F15_MINUTES_MISSING"
    post_send = sorted((bar for bar in bars
                        if str(bar.get("date", day))[:10] == day
                        and _minute(bar.get("minute")) > sent_minute),
                       key=lambda bar: _minute(bar.get("minute")))
    if not post_send:
        return None, "NO_POST_SEND_MINUTES"

    entry_open = _float(post_send[0].get("open"))
    if entry_open is None or not math.isclose(entry_open, entry, rel_tol=1e-8, abs_tol=1e-6):
        return None, "ENTRY_OPEN_MISMATCH"
    minute_highs = []
    for bar in post_send:
        candle = _valid_ohlc((bar.get("open"), bar.get("high"), bar.get("low"), bar.get("close")))
        if candle is None:
            return None, "INVALID_POST_SEND_MINUTE_OHLC"
        minute_highs.append(candle["high"])

    placeholders = ",".join("?" for _ in future_days)
    fetched = conn.execute(
        "SELECT day,open,high,low,close FROM daily_ohlcv "
        f"WHERE symbol=? AND day IN ({placeholders}) ORDER BY day", (symbol, *future_days)
    ).fetchall()
    by_day = {}
    for values in fetched:
        candle = _valid_ohlc(values[1:])
        if candle is None:
            return None, "INVALID_D5_DAILY_OHLC"
        by_day[str(values[0])[:10]] = candle
    if len(fetched) != 5 or len(by_day) != 5 or any(d not in by_day for d in future_days):
        return None, "D5_DAILY_BAR_MISSING"
    highest = max([entry, *minute_highs, *(by_day[d]["high"] for d in future_days)])
    return (highest / entry - 1) * 100, None


def _linear_percentile(values, p):
    values = sorted(values)
    if not values:
        return None
    position = (len(values) - 1) * p
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return values[lower]
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


def _mean_median(values):
    values = [v for v in values if v is not None]
    return (mean(values), median(values), len(values)) if values else (None, None, 0)


def _summarize(rows):
    out = {"n_signals": len(rows)}
    for prefix, label in (("hit_10pct_d3", "d3_10pct"), ("hit_20pct_d5", "d5_20pct")):
        statuses = [str(row.get(f"{prefix}_status") or "UNKNOWN").upper() for row in rows]
        valid = sum(s in {"HIT", "NOT_HIT"} for s in statuses)
        hits = sum(s == "HIT" for s in statuses)
        days = [_float(row.get(f"{prefix}_days_after_signal"))
                for row, status in zip(rows, statuses) if status == "HIT"]
        days = [d for d in days if d is not None]
        out.update({f"{label}_hits": hits, f"{label}_valid_n": valid,
                    f"{label}_rate": hits / valid if valid else None,
                    f"{label}_unknown_n": sum(s == "UNKNOWN" for s in statuses),
                    f"{label}_censored_n": sum(s == "CENSORED" for s in statuses),
                    f"{label}_hit_days_n": len(days),
                    f"{label}_hit_days_mean": mean(days) if days else None,
                    f"{label}_hit_days_median": median(days) if days else None})
        adverse_field = f"{prefix}_max_adverse_before_hit_pct"
        adverse = [_float(row.get(adverse_field)) for row, status in zip(rows, statuses)
                   if status == "HIT"]
        adverse = [v for v in adverse if v is not None]
        out.update({f"{label}_pre_hit_mae_n": len(adverse),
                    f"{label}_pre_hit_mae_mean_pct": mean(adverse) if adverse else None,
                    f"{label}_pre_hit_mae_median_pct": median(adverse) if adverse else None})

    mae = [_float(r.get("d5_full_mae_pct")) for r in rows]
    mae = [v for v in mae if v is not None]
    close = [_float(r.get("d5_close_return_pct")) for r in rows]
    close = [v for v in close if v is not None]
    mfe = [_float(r.get("d5_full_mfe_pct")) for r in rows]
    mfe = [v for v in mfe if v is not None]
    d5_risk_rows = [r for r in rows if _float(r.get("d5_full_mae_pct")) is not None]
    down5 = sum(_bool(r.get("d5_fell_5pct")) for r in d5_risk_rows)
    down10 = sum(_bool(r.get("d5_fell_10pct")) for r in d5_risk_rows)
    out.update({
        "d5_mae_n": len(mae), "d5_mae_mean_pct": mean(mae) if mae else None,
        "d5_mae_median_pct": median(mae) if mae else None,
        "d5_down5_n": down5, "d5_down5_rate": down5 / len(d5_risk_rows) if d5_risk_rows else None,
        "d5_down10_n": down10, "d5_down10_rate": down10 / len(d5_risk_rows) if d5_risk_rows else None,
        "d5_close_n": len(close), "d5_close_mean_pct": mean(close) if close else None,
        "d5_close_median_pct": median(close) if close else None,
        "d5_mfe_n": len(mfe), "d5_mfe_mean_pct": mean(mfe) if mfe else None,
        "d5_mfe_median_pct": median(mfe) if mfe else None,
        "d5_mfe_p75_pct": _linear_percentile(mfe, 0.75),
        "d5_mfe_p90_pct": _linear_percentile(mfe, 0.90),
    })
    return out


def _stats(classified):
    rows = list(classified)
    groups = [("REFERENCE_NOT_FOUR", [r for r in rows if r["quality_group"] == "NOT_FOUR"]),
              ("REFERENCE_PURE_FOUR", [r for r in rows if r["quality_group"] == "PURE_FOUR"]),
              ("REFERENCE_SIX", [r for r in rows if r["quality_group"] == "SIX"])]
    output = [{"dimension": "reference", "category": name, **_summarize(group)}
              for name, group in groups]
    target = [r for r in rows if r["quality_group"] == "NOT_FOUR"]
    for dimension, (field, categories) in FEATURES.items():
        normalized = []
        for row in target:
            value = str(row.get(field) or "UNKNOWN")
            normalized.append((row, value if value in categories else "UNKNOWN"))
        for category in categories:
            group = [row for row, value in normalized if value == category]
            output.append({"dimension": dimension, "category": category, **_summarize(group)})
    return output


def _write_csv(path, rows):
    fields = sorted({key for row in rows for key in row})
    with Path(path).open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _fmt(value):
    return f"{value:.2f}" if value is not None else "n/a"


def _fmt_rate(hits, valid, rate):
    return f"{hits}/{valid} {rate:.1%}" if rate is not None else f"{hits}/{valid} n/a"


def _fmt_pct(value):
    return f"{value:.1%}" if value is not None else "n/a"


def run(input_csv=DEFAULT_INPUT, f15_root=DEFAULT_F15, db_path=DEFAULT_DB,
        calendar_path=DEFAULT_CALENDAR, out=OUT, expected_total=EXPECTED_TOTAL,
        expected_counts=None):
    input_csv, f15_root, db_path, calendar_path, out = map(
        Path, (input_csv, f15_root, db_path, calendar_path, out))
    expected_counts = dict(EXPECTED_COUNTS if expected_counts is None else expected_counts)
    for path in (input_csv, f15_root, db_path, calendar_path):
        if not path.exists():
            raise RuntimeError(f"STOP_MISSING_SOURCE {path}")
    with input_csv.open(newline="", encoding="utf-8-sig") as handle:
        source_rows = list(csv.DictReader(handle))
    if expected_total is not None and len(source_rows) != expected_total:
        raise RuntimeError(f"STOP_INPUT_COUNT expected={expected_total} actual={len(source_rows)}")
    quality_counts = Counter(str(row.get("quality_group") or "UNKNOWN") for row in source_rows)
    actual_counts = {key: quality_counts.get(key, 0) for key in expected_counts}
    if actual_counts != expected_counts:
        raise RuntimeError(f"STOP_QUALITY_GROUP_COUNTS expected={expected_counts} actual={actual_counts}")
    if sum(actual_counts.values()) != len(source_rows):
        raise RuntimeError("STOP_UNRECOGNIZED_QUALITY_GROUP")
    keys = [_key(row) for row in source_rows]
    if any(not all(key) for key in keys) or len(keys) != len(set(keys)):
        raise RuntimeError("STOP_INVALID_OR_DUPLICATE_IDENTITY")

    calendar = _read_calendar(calendar_path)
    conn = _connect_readonly(db_path)
    enriched, mfe_reasons = [], Counter()
    mfe_reused_n = mfe_rebuilt_n = mfe_unknown_n = 0
    try:
        for row, key in zip(source_rows, keys):
            copied = dict(row)
            if row.get("quality_group") == "UNKNOWN":
                copied["d5_full_mfe_source"] = "NOT_ANALYZED_UNKNOWN_QUALITY"
                enriched.append(copied)
                continue
            existing_mfe = _float(row.get("d5_full_mfe_pct"))
            policy = str(row.get("d5_full_mfe_policy") or "")
            if existing_mfe is not None and policy == MFE_POLICY:
                copied["d5_full_mfe_pct"] = existing_mfe
                copied["d5_full_mfe_source"] = "REUSED_MATCHING_POLICY"
                mfe_reused_n += 1
            else:
                record, reason = _find_f15(f15_root, key)
                if record is None:
                    value = None
                    reason = reason or "F15_RECORD_MISSING"
                else:
                    value, reason = _d5_mfe(copied, record, conn, calendar)
                copied["d5_full_mfe_pct"] = value
                copied["d5_full_mfe_source"] = "REBUILT_F15_DAILY_READONLY" if value is not None else "UNKNOWN"
                copied["d5_full_mfe_policy"] = MFE_POLICY
                copied["d5_full_mfe_reason"] = reason or ""
                if value is None:
                    mfe_reasons[reason or "UNKNOWN"] += 1
                    mfe_unknown_n += 1
                else:
                    mfe_rebuilt_n += 1
            enriched.append(copied)
    finally:
        conn.close()

    summaries = _stats(enriched)
    out.mkdir(parents=True, exist_ok=True)
    _write_csv(out / "quality_not_four_feature_review_v1_signals.csv", enriched)
    _write_csv(out / "quality_not_four_feature_review_v1_summary.csv", summaries)
    summary = {
        "status": "PASS", "input_n": len(source_rows),
        "quality_group_counts": actual_counts,
        "primary_group": "NOT_FOUR",
        "mfe_definition": MFE_POLICY,
        "mfe_reused_matching_policy_n": mfe_reused_n,
        "mfe_rebuilt_n": mfe_rebuilt_n,
        "mfe_unknown_n": mfe_unknown_n,
        "mfe_unknown_reasons": dict(sorted(mfe_reasons.items())),
        "existing_performance_columns": "copied unchanged from quality_advantage_mature_d5_signals.csv",
        "percentile_method": "linear interpolation on sorted values at (n-1)*p",
        "groups": summaries,
        "outputs": {"signals": str(out / "quality_not_four_feature_review_v1_signals.csv"),
                    "summary": str(out / "quality_not_four_feature_review_v1_summary.csv"),
                    "summary_json": str(out / "quality_not_four_feature_review_v1_summary.json")},
    }
    (out / "quality_not_four_feature_review_v1_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"INPUT={len(source_rows)} | NOT_FOUR={actual_counts.get('NOT_FOUR', 0)} | "
          f"PURE_FOUR_REF={actual_counts.get('PURE_FOUR', 0)} | SIX_REF={actual_counts.get('SIX', 0)} | "
          f"UNKNOWN={actual_counts.get('UNKNOWN', 0)} | MFE reused={mfe_reused_n} "
          f"rebuilt={summary['mfe_rebuilt_n']} unknown={summary['mfe_unknown_n']}")
    print("DIMENSION | CATEGORY | N | D3 +10 hit/valid | D5 +20 hit/valid | "
          "hit-days mean/median D3;D5 | pre-hit MAE D3/D5 mean/median(n) | "
          "D5 MAE mean/median(n) | down5/down10 | D5 close mean/median(n) | D5 MFE mean/median/P75/P90(n)")
    for item in summaries:
        print(f"{item['dimension']} | {item['category']} | {item['n_signals']} | "
              f"{_fmt_rate(item['d3_10pct_hits'], item['d3_10pct_valid_n'], item['d3_10pct_rate'])} "
              f"U{item['d3_10pct_unknown_n']}/C{item['d3_10pct_censored_n']} | "
              f"{_fmt_rate(item['d5_20pct_hits'], item['d5_20pct_valid_n'], item['d5_20pct_rate'])} "
              f"U{item['d5_20pct_unknown_n']}/C{item['d5_20pct_censored_n']} | "
              f"{_fmt(item['d3_10pct_hit_days_mean'])}/{_fmt(item['d3_10pct_hit_days_median'])}(n={item['d3_10pct_hit_days_n']});"
              f"{_fmt(item['d5_20pct_hit_days_mean'])}/{_fmt(item['d5_20pct_hit_days_median'])}(n={item['d5_20pct_hit_days_n']}) | "
              f"{_fmt(item['d3_10pct_pre_hit_mae_mean_pct'])}/{_fmt(item['d3_10pct_pre_hit_mae_median_pct'])}(n={item['d3_10pct_pre_hit_mae_n']});"
              f"{_fmt(item['d5_20pct_pre_hit_mae_mean_pct'])}/{_fmt(item['d5_20pct_pre_hit_mae_median_pct'])}(n={item['d5_20pct_pre_hit_mae_n']}) | "
              f"{_fmt(item['d5_mae_mean_pct'])}/{_fmt(item['d5_mae_median_pct'])}(n={item['d5_mae_n']}) | "
              f"{item['d5_down5_n']}/{item['d5_mae_n']} {_fmt_pct(item['d5_down5_rate'])}/"
              f"{item['d5_down10_n']}/{item['d5_mae_n']} {_fmt_pct(item['d5_down10_rate'])} | "
              f"{_fmt(item['d5_close_mean_pct'])}/{_fmt(item['d5_close_median_pct'])}(n={item['d5_close_n']}) | "
              f"{_fmt(item['d5_mfe_mean_pct'])}/{_fmt(item['d5_mfe_median_pct'])}/"
        f"{_fmt(item['d5_mfe_p75_pct'])}/{_fmt(item['d5_mfe_p90_pct'])}(n={item['d5_mfe_n']})")
    print(f"outputs={out}; original performance columns retained")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default=str(DEFAULT_INPUT))
    parser.add_argument("--f15-root", default=str(DEFAULT_F15))
    parser.add_argument("--db-path", default=str(DEFAULT_DB))
    parser.add_argument("--calendar", default=str(DEFAULT_CALENDAR))
    parser.add_argument("--out", default=str(OUT))
    parser.add_argument("--expected-total", type=int, default=EXPECTED_TOTAL)
    args = parser.parse_args()
    try:
        run(args.input, args.f15_root, args.db_path, args.calendar,
            args.out, args.expected_total)
    except Exception as exc:
        raise SystemExit(f"STOP: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()

