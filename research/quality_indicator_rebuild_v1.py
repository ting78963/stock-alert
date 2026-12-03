"""Rebuild single-factor recognition-time indicators for exploratory outcomes.

Reads the already-produced all_valid_signals.csv and matching F15 trajectories,
plus completed daily bars from the existing SQLite database in read-only mode.
Outcome columns are copied unchanged; this program does not recompute returns.
All minute inputs are bounded by recognition time. OSC excludes recognition minute.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime
import json
import math
import os
import sys
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

ROOT = Path("/var/data/stock-alert")
OUT = Path("/tmp/quality_exploratory_v1")
DEFAULT_INPUT = OUT / "all_valid_signals.csv"
DEFAULT_F15 = ROOT / "f15_eod" / "trajectory_v1"
DEFAULT_DB = ROOT / "shared_history_stage_v1.sqlite3"


def _load_helpers(project_root=None):
    candidates = [Path(project_root) if project_root else None,
                  Path(os.environ["STOCK_ALERT_ROOT"]) if os.environ.get("STOCK_ALERT_ROOT") else None,
                  Path("/opt/render/project/src"), Path.cwd()]
    for root in candidates:
        if root and (root / "line_indicator_calculations_v1.py").is_file():
            value = str(root.resolve())
            if value not in sys.path:
                sys.path.insert(0, value)
            break
    from line_indicator_calculations_v1 import macd, ma_cross_day, weekly_kd_label
    from line_indicator_history_reader_v1 import completed_daily_rows
    from line_indicator_partial_day_v1 import append_partial_day
    from line_quality_hint_v1 import _weekly_rows
    return macd, ma_cross_day, weekly_kd_label, completed_daily_rows, append_partial_day, _weekly_rows


def _float(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _minute(value):
    return str(value or "")[:5]


def _normalize_minute_rows(rows):
    """Copy F15 bars and normalize supported labels for the existing aggregator."""
    normalized = []
    for row in rows:
        raw = str(row.get("minute", "")).strip()
        try:
            if len(raw) == 5:
                parsed = datetime.strptime(raw, "%H:%M")
            elif len(raw) == 8:
                parsed = datetime.strptime(raw, "%H:%M:%S")
            else:
                return None
        except ValueError:
            return None
        copied = dict(row)
        copied["minute"] = parsed.strftime("%H:%M:%S")
        normalized.append(copied)
    return normalized


def _key(row):
    return (str(row.get("date", ""))[:10], str(row.get("stock_id", "")).zfill(4),
            str(row.get("signal_type", "")).upper(), _minute(row.get("recognition_time")))


def _f15_key(record):
    identity = record.get("identity") or {}
    return (str(identity.get("date", ""))[:10], str(identity.get("stock_id", "")).zfill(4),
            str(identity.get("signal_class", "")).upper(), _minute(identity.get("recognition_time")))


def _unknown(reason):
    return {
        "rebuild_status": "UNKNOWN", "rebuild_reason": reason,
        "recognition_price": None,
        **{f"ma{n}": None for n in (5, 10, 20, 100)},
        **{f"price_vs_ma{n}": "UNKNOWN" for n in (5, 10, 20, 100)},
        "osc": None, "osc_sign": "UNKNOWN", "osc_delta": None,
        "osc_trend": "UNKNOWN", "weekly_kd": "UNKNOWN",
        "ma_cross_day_1_5": "UNKNOWN",
    }


def _position(price, value):
    if price is None or value is None:
        return "UNKNOWN"
    if math.isclose(price, value, rel_tol=0.0, abs_tol=1e-9):
        return "EQUAL"
    return "ABOVE" if price > value else "BELOW"


def _rebuild_features(record, history, helpers):
    """Use only prior completed days and F15 minute rows through recognition."""
    macd, ma_cross_day, weekly_kd_label, _daily_reader, append_partial_day, weekly_rows = helpers
    identity = record.get("identity") or {}
    day = str(identity.get("date", ""))[:10]
    rec = _minute(identity.get("recognition_time"))
    if not day or len(rec) != 5 or not isinstance(history, list):
        return _unknown("INVALID_IDENTITY_OR_HISTORY")
    if len(history) < 90:
        return _unknown("COMPLETED_HISTORY_LT_90")
    if any(str(row.get("date", ""))[:10] >= day for row in history):
        return _unknown("DAILY_HISTORY_CONTAINS_SIGNAL_DAY_OR_FUTURE")

    all_minutes = record.get("trajectory_raw_1m") or []
    same_day = [bar for bar in all_minutes if str(bar.get("date", day))[:10] == day]
    matching = [bar for bar in same_day if _minute(bar.get("minute")) == rec]
    if len(matching) != 1:
        return _unknown("RECOGNITION_MINUTE_MISSING_OR_AMBIGUOUS")
    price = _float(matching[0].get("close"))
    if price is None or price <= 0:
        return _unknown("INVALID_RECOGNITION_MINUTE_CLOSE")
    anchor = _float((record.get("causal_anchor") or {}).get("recognition_price"))
    if anchor is not None and not math.isclose(price, anchor, rel_tol=1e-8, abs_tol=1e-6):
        return _unknown("CAUSAL_ANCHOR_MINUTE_PRICE_MISMATCH")

    # T0 minute is included for price/MA, weekly KD and MA-cross-day state.
    through_t0_raw = [bar for bar in same_day if _minute(bar.get("minute")) <= rec]
    through_t0 = _normalize_minute_rows(through_t0_raw)
    if through_t0 is None:
        return _unknown("INVALID_AS_OF_MINUTE_TIME")
    rows = append_partial_day(history, through_t0, day)
    if rows is None:
        return _unknown("AS_OF_PARTIAL_DAY_INVALID")
    closes = [_float(row.get("close")) for row in rows]
    if any(value is None or value <= 0 for value in closes):
        return _unknown("INVALID_AS_OF_CLOSE_SERIES")

    result = {"rebuild_status": "PARTIAL", "rebuild_reason": None,
              "recognition_price": price}
    for period in (5, 10, 20, 100):
        if len(closes) < period:
            result[f"ma{period}"] = None
            result[f"price_vs_ma{period}"] = "UNKNOWN"
        else:
            value = sum(closes[-period:]) / period
            result[f"ma{period}"] = value
            result[f"price_vs_ma{period}"] = _position(price, value)

    # Match line_quality_hint_v1: recognition minute is strictly excluded from OSC.
    before_t0_raw = [bar for bar in same_day if _minute(bar.get("minute")) < rec]
    before_t0 = _normalize_minute_rows(before_t0_raw)
    if before_t0 is None:
        return _unknown("INVALID_PRE_RECOGNITION_MINUTE_TIME")
    osc_rows = append_partial_day(history, before_t0, day) if before_t0 else None
    if osc_rows is None:
        osc_rows = history
    osc_result = macd([row["close"] for row in osc_rows])
    osc = osc_result.get("hist")
    previous_osc = osc_result.get("prev_hist")
    delta = round(osc - previous_osc, 4) if osc is not None and previous_osc is not None else None
    result["osc"] = osc
    result["osc_delta"] = delta
    result["osc_sign"] = ("UNKNOWN" if osc is None else
                          "POSITIVE" if osc > 0 else "NEGATIVE" if osc < 0 else "ZERO")
    result["osc_trend"] = ("UNKNOWN" if delta is None else
                           "RISING" if delta > 0 else "FALLING" if delta < 0 else "FLAT")

    weeks = weekly_rows(rows)
    # weekly_kd_label() needs six KD points after its initial 9-week window.
    if len(rows) < 30 or len(weeks) < 14:
        result["weekly_kd"] = "UNKNOWN"
    else:
        result["weekly_kd"] = weekly_kd_label(rows) or "NO_CROSS"
    if len(rows) < 25:
        result["ma_cross_day_1_5"] = "UNKNOWN"
    else:
        cross_day = ma_cross_day(rows)
        result["ma_cross_day_1_5"] = f"DAY_{cross_day}" if cross_day else "NO_CROSS_1_TO_5"
    result["rebuild_status"] = "EVALUATED" if any(
        result[f"price_vs_ma{n}"] != "UNKNOWN" for n in (5, 10, 20, 100)) else "PARTIAL"
    return result


def _outcome_summary(rows, status_prefix, adverse_suffix):
    statuses = [str(row.get(f"{status_prefix}_status") or "UNKNOWN").upper() for row in rows]
    known = sum(value in {"HIT", "NOT_HIT"} for value in statuses)
    hits = sum(value == "HIT" for value in statuses)
    adverse = [_float(row.get(f"{status_prefix}_{adverse_suffix}"))
               for row, value in zip(rows, statuses) if value == "HIT"]
    adverse = [value for value in adverse if value is not None]
    return {
        "n_known": known, "hits": hits, "rate": hits / known if known else None,
        "unknown_n": sum(value == "UNKNOWN" for value in statuses),
        "censored_n": sum(value == "CENSORED" for value in statuses),
        "hit_pre_target_adverse_n": len(adverse),
        "hit_pre_target_adverse_mean_pct": mean(adverse) if adverse else None,
        "hit_pre_target_adverse_median_pct": median(adverse) if adverse else None,
    }


DIMENSIONS = {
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


def _statistics(rows):
    output = []
    for dimension, (field, categories) in DIMENSIONS.items():
        buckets = defaultdict(list)
        for row in rows:
            category = str(row.get(field) or "UNKNOWN")
            buckets[category if category in categories else "UNKNOWN"].append(row)
        for category in categories:
            group = buckets[category]
            output.append({
                "dimension": dimension, "category": category, "n_signals": len(group),
                "feature_unknown_n": sum(str(row.get(field) or "UNKNOWN") == "UNKNOWN" for row in group),
                "near_limit_2day_proxy": _outcome_summary(group, "near_limit_2day_proxy",
                                                           "max_adverse_before_proxy_pct"),
                "hit_10pct_d3": _outcome_summary(group, "hit_10pct_d3",
                                                  "max_adverse_before_hit_pct"),
                "hit_20pct_d5": _outcome_summary(group, "hit_20pct_d5",
                                                  "max_adverse_before_hit_pct"),
            })
    return output


def _rate_text(summary):
    rate = summary["rate"]
    rate_text = f"{rate:.1%}" if rate is not None else "n/a"
    return (f"{summary['hits']}/{summary['n_known']} {rate_text} "
            f"U{summary['unknown_n']}/C{summary['censored_n']}")


def _find_f15(root, key):
    day, sid, signal_type, _minute_value = key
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
        if _f15_key(record) == key and event.get("line_sent") is True:
            matches.append(record)
    return (matches[0], None) if len(matches) == 1 else (None, "F15_IDENTITY_MISSING_OR_AMBIGUOUS")


def _write_csv(path, rows):
    fields = sorted({key for row in rows for key in row})
    with Path(path).open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def run(input_csv=DEFAULT_INPUT, f15_root=DEFAULT_F15, db_path=DEFAULT_DB,
        out=OUT, project_root=None, expected_count=609):
    input_csv, f15_root, db_path, out = map(Path, (input_csv, f15_root, db_path, out))
    for path in (input_csv, f15_root, db_path):
        if not path.exists():
            raise RuntimeError(f"STOP_MISSING_SOURCE {path}")
    helpers = _load_helpers(project_root)
    from line_indicator_history_reader_v1 import completed_daily_rows
    with input_csv.open(newline="", encoding="utf-8-sig") as handle:
        source_rows = list(csv.DictReader(handle))
    if expected_count is not None and len(source_rows) != expected_count:
        raise RuntimeError(f"STOP_INPUT_COUNT expected={expected_count} actual={len(source_rows)}")
    keys = [_key(row) for row in source_rows]
    if any(not all(key) for key in keys) or len(set(keys)) != len(keys):
        raise RuntimeError("STOP_INVALID_OR_DUPLICATE_OUTCOME_IDENTITY")
    if any(key[2] not in {"P1", "A", "B", "C"} for key in keys):
        raise RuntimeError("STOP_OUTCOME_INPUT_CONTAINS_VCP_OR_UNKNOWN_CLASS")

    out.mkdir(parents=True, exist_ok=True)
    rebuilt = []
    identity_missing = 0
    for source, key in zip(source_rows, keys):
        record, reason = _find_f15(f15_root, key)
        if record is None:
            identity_missing += 1
            features = _unknown(reason)
        else:
            history = completed_daily_rows(key[1], key[0], db_path=str(db_path), limit=180)
            features = (_unknown("COMPLETED_DAILY_HISTORY_MISSING_OR_INVALID")
                        if history is None else _rebuild_features(record, history, helpers))
        # Preserve all previously calculated performance/status columns verbatim.
        rebuilt.append({**source, **features,
                        "indicator_source_policy": "F15 minutes <= recognition; completed SQLite daily bars < signal day",
                        "osc_policy": "existing quality research method; strictly before recognition minute"})

    stats = _statistics(rebuilt)
    _write_csv(out / "indicator_rebuild.csv", rebuilt)
    flat_stats = []
    for item in stats:
        row = {"dimension": item["dimension"], "category": item["category"],
               "n_signals": item["n_signals"], "feature_unknown_n": item["feature_unknown_n"]}
        for field in ("near_limit_2day_proxy", "hit_10pct_d3", "hit_20pct_d5"):
            row.update({f"{field}_{name}": value for name, value in item[field].items()})
        flat_stats.append(row)
    _write_csv(out / "indicator_summary.csv", flat_stats)
    summary = {
        "status": "PASS" if not identity_missing else "PARTIAL",
        "input_signals": len(source_rows), "f15_identity_missing": identity_missing,
        "indicator_evaluated": sum(row["rebuild_status"] == "EVALUATED" for row in rebuilt),
        "indicator_partial": sum(row["rebuild_status"] == "PARTIAL" for row in rebuilt),
        "indicator_unknown": sum(row["rebuild_status"] == "UNKNOWN" for row in rebuilt),
        "outcomes_recomputed": False,
        "outcome_source": "all_valid_signals.csv columns copied unchanged",
        "causal_policy": "T0 minute included for price/MA/weekly KD/MA cross; excluded from OSC; SQLite rows < signal day",
        "statistics": stats,
        "outputs": {"rebuilt": str(out / "indicator_rebuild.csv"),
                    "summary_csv": str(out / "indicator_summary.csv"),
                    "summary_json": str(out / "indicator_summary.json")},
    }
    (out / "indicator_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"INPUT signals={len(source_rows)}; F15 identity missing={identity_missing}; "
          f"evaluated={summary['indicator_evaluated']}; partial={summary['indicator_partial']}; "
          f"unknown={summary['indicator_unknown']}; outcomes_recomputed=false")
    print("FEATURE | CATEGORY | N | near-limit rate (U/C) | D3 +10 rate (U/C) | D5 +20 rate (U/C) | pre-hit MAE mean near/D3/D5 %")
    for item in stats:
        near, d3, d5 = (item[name] for name in ("near_limit_2day_proxy", "hit_10pct_d3", "hit_20pct_d5"))
        adverse_values = [near["hit_pre_target_adverse_mean_pct"],
                          d3["hit_pre_target_adverse_mean_pct"],
                          d5["hit_pre_target_adverse_mean_pct"]]
        adverse_text = "/".join(f"{value:.2f}" if value is not None else "NA"
                                 for value in adverse_values)
        print(f"{item['dimension']} | {item['category']} | {item['n_signals']} | "
              f"{_rate_text(near)} | {_rate_text(d3)} | {_rate_text(d5)} | {adverse_text}")
    print(f"outputs={out}; the 609-row detail is saved, not printed")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default=str(DEFAULT_INPUT))
    parser.add_argument("--f15-root", default=str(DEFAULT_F15))
    parser.add_argument("--db-path", default=str(DEFAULT_DB))
    parser.add_argument("--out", default=str(OUT))
    parser.add_argument("--project-root", default=None)
    parser.add_argument("--expected-count", type=int, default=609)
    args = parser.parse_args()
    try:
        run(args.input, args.f15_root, args.db_path, args.out,
            project_root=args.project_root, expected_count=args.expected_count)
    except Exception as exc:
        raise SystemExit(f"STOP: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()

