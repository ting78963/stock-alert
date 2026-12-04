"""Independent, stratified audit of the saved 6-7% recognition-gain association.

Uses the fixed quality_exploratory_v1 mother tables and one already-saved
rapid-upside study's per-signal horizon detail. It does not fetch market data,
rebuild indicators, rescan F15, or write to source data.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import runpy
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from statistics import mean, median

ROOT_DEFAULT = Path("/var/data/stock-alert")
RUN_DEFAULT = ROOT_DEFAULT / "research" / "quality_exploratory_v1" / "20261203T135612Z"
CUTOFF = "2026-12-02"
EXPECTED = {"signals": 609, "indicator_rows": 609, "indicator_evaluated": 601,
            "mature_d5": 518}
QUALITY_EXPECTED = {"PURE_FOUR": 166, "SIX": 4, "NOT_FOUR": 344, "UNKNOWN": 4}
GAIN_BINS = ("NEGATIVE", "0-1%", "1-2%", "2-3%", "3-4%", "4-5%",
             "5-6%", "6-7%", "7-8%", "8-9%", "9%+", "UNKNOWN")
TARGETS = (
    ("NEAR_LIMIT_D0_D1", "near_limit_2day_proxy", "near_limit_2day_proxy_max_adverse_before_proxy_pct"),
    ("MFE_10PCT_D3", "hit_10pct_d3", ""),
    ("MFE_20PCT_D5", "hit_20pct_d5", ""),
)
QUALITY_GROUPS = ("NOT_FOUR", "PURE_FOUR", "SIX", "UNKNOWN")
MARKET_GROUPS = ("BULL", "WEAK", "BEAR", "SIDEWAYS", "UNKNOWN")
DIMENSIONS = ("ALL", "SIGNAL_CLASS", "QUALITY_GROUP", "MARKET_REGIME")
HORIZONS = ("D3", "D5", "D10", "D15")
MIN_N = 30


def _identity(row):
    result = (str(row.get("date", ""))[:10],
              str(row.get("stock_id", "")).zfill(4),
              str(row.get("signal_type", row.get("signal_class", ""))).upper(),
              str(row.get("recognition_time", ""))[:5])
    return result if all(result) else None


def _read_csv(path):
    with Path(path).open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    ids = [_identity(r) for r in rows]
    if any(x is None for x in ids) or len(ids) != len(set(ids)):
        raise RuntimeError(f"INVALID_OR_DUPLICATE_IDENTITY:{path}")
    return rows


def _read_detail_csv(path):
    """Read the per-signal *per-horizon* table (one signal has four rows)."""
    with Path(path).open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    keys = [(_identity(row), str(row.get("horizon", "")).upper()) for row in rows]
    if any(identity is None or horizon not in HORIZONS for identity, horizon in keys):
        raise RuntimeError(f"INVALID_MFE_DETAIL_IDENTITY_OR_HORIZON:{path}")
    if len(keys) != len(set(keys)):
        raise RuntimeError(f"DUPLICATE_MFE_DETAIL_IDENTITY_HORIZON:{path}")
    return rows


def _gain_bucket(value):
    try:
        x = float(value)
        if not math.isfinite(x):
            return "UNKNOWN"
    except (TypeError, ValueError):
        return "UNKNOWN"
    if x < 0:
        return "NEGATIVE"
    if x >= 9:
        return "9%+"
    low = int(math.floor(x))
    return f"{low}-{low + 1}%"


def _market_bucket(value):
    text = str(value or "").strip()
    labels = {
        "BULL": "BULL", "BULLISH": "BULL", "多頭": "BULL", "偏多": "BULL", "多方": "BULL",
        "WEAK": "WEAK", "WEAKNESS": "WEAK", "弱勢": "WEAK", "偏弱": "WEAK",
        "BEAR": "BEAR", "BEARISH": "BEAR", "空頭": "BEAR", "偏空": "BEAR", "空方": "BEAR",
        "SIDEWAYS": "SIDEWAYS", "NEUTRAL": "SIDEWAYS", "盤整": "SIDEWAYS", "中性": "SIDEWAYS",
    }
    return labels.get(text.upper(), labels.get(text, "UNKNOWN"))


def _market_assignments(signals, raw_json, class_py, market_helper):
    ns = runpy.run_path(str(market_helper), run_name="_gain_6_7_market_helper")
    pairer = ns.get("_original_market_labels")
    if not callable(pairer):
        raise RuntimeError("ORIGINAL_MARKET_PAIRING_HELPER_MISSING")
    labels = pairer(raw_json, class_py)
    assigned = {}
    raw_counts = Counter()
    for row in signals:
        key = _identity(row)
        raw = str(labels.get(key[:3], "")).strip()
        group = _market_bucket(raw)
        reason = "" if raw and group != "UNKNOWN" else ("NO_ORIGINAL_RESEARCH_PAIR" if not raw else "UNRECOGNIZED_MARKET_LABEL")
        assigned[key] = (raw, group, reason)
        raw_counts[raw or "<NO_PAIR>"] += 1
    return assigned, dict(raw_counts)


def _quality_value(quality_by_id, key):
    return quality_by_id.get(key, "NOT_IN_MATURE_QUALITY_COHORT")


def _dimensions(row):
    return {
        "ALL": "ALL",
        "SIGNAL_CLASS": row["signal_class"],
        "QUALITY_GROUP": row["quality_group"],
        "MARKET_REGIME": row["market_regime"],
    }


def _number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _outcome_adverse(row, status, prefix, near_adverse_field=""):
    if prefix == "near_limit_2day_proxy":
        return _number(row.get(near_adverse_field))
    field = f"{prefix}_max_adverse_before_hit_pct" if status == "HIT" else f"{prefix}_max_adverse_window_pct"
    return _number(row.get(field))


def _mean_or_none(values):
    values = [x for x in values if x is not None]
    return mean(values) if values else None


def _median_or_none(values):
    values = [x for x in values if x is not None]
    return median(values) if values else None


def _target_rows(all_rows, indicator_rows, mature_rows, quality_by_id, market_by_id):
    indicator_by_id = {_identity(r): r for r in indicator_rows}
    mature_by_id = {_identity(r): r for r in mature_rows}
    outputs = {name: [] for name, _, _ in TARGETS}
    for signal in all_rows:
        key = _identity(signal)
        indicator = indicator_by_id[key]
        _, market, market_reason = market_by_id[key]
        quality = _quality_value(quality_by_id, key)
        features = {
            "date": key[0], "stock_id": key[1], "signal_class": key[2], "recognition_time": key[3],
            "recognition_gain_pct": _number(signal.get("recognition_gain_pct")),
            "gain_bucket": _gain_bucket(signal.get("recognition_gain_pct")),
            "quality_group": quality, "market_regime": market, "market_mapping_reason": market_reason,
        }
        for target_name, prefix, near_field in TARGETS:
            source = signal if prefix == "near_limit_2day_proxy" else indicator
            if prefix == "hit_20pct_d5":
                source = mature_by_id.get(key)
                if source is None:
                    continue
            status = str((source or {}).get(f"{prefix}_status") or "UNKNOWN").upper()
            adverse = _outcome_adverse(source or {}, status, prefix, near_field)
            outputs[target_name].append({**features, "status": status, "adverse_pct": adverse,
                                         "hit_days": _number((source or {}).get(f"{prefix}_days_after_signal"))})
    return outputs


def _target_statistics(target_rows):
    table = []
    dates = []
    for target, records in target_rows.items():
        for dimension in DIMENSIONS:
            strata = sorted({r[dimension.lower()] if dimension != "ALL" else "ALL" for r in records
                             if dimension != "QUALITY_GROUP" or r["quality_group"] in QUALITY_GROUPS})
            for stratum in strata:
                # Quality classifications are supported only for the fixed mature-D5 cohort.
                selected = [r for r in records
                            if (r[dimension.lower()] if dimension != "ALL" else "ALL") == stratum]
                if dimension == "QUALITY_GROUP":
                    selected = [r for r in selected if r["quality_group"] in QUALITY_GROUPS]
                buckets = {}
                for bucket in GAIN_BINS:
                    raw = [r for r in selected if r["gain_bucket"] == bucket]
                    complete = [r for r in raw if r["status"] in {"HIT", "NOT_HIT"}]
                    hits = [r for r in complete if r["status"] == "HIT"]
                    adverse = [r["adverse_pct"] for r in complete if r["adverse_pct"] is not None]
                    hit_days = [r["hit_days"] for r in hits if r["hit_days"] is not None]
                    buckets[bucket] = {"input_n": len(raw), "complete_n": len(complete),
                                       "hit_n": len(hits), "rate": len(hits) / len(complete) if complete else None,
                                       "adverse_mean": _mean_or_none(adverse),
                                       "adverse_median": _median_or_none(adverse),
                                       "hit_days_median": _median_or_none(hit_days)}
                    if bucket == "6-7%":
                        for day in sorted({r["date"] for r in complete}):
                            day_rows = [r for r in complete if r["date"] == day]
                            dates.append({"target": target, "dimension": dimension, "stratum": stratum,
                                          "gain_bucket": bucket, "signal_date": day,
                                          "input_n": len(day_rows),
                                          "hit_n": sum(r["status"] == "HIT" for r in day_rows)})
                hit = buckets["6-7%"]
                # Unknown recognition gains are reported separately, never folded
                # into the comparison population of known non-6-7% intervals.
                others = [r for b, r in buckets.items()
                          if b not in {"6-7%", "UNKNOWN"} and r["complete_n"]]
                other_n = sum(r["complete_n"] for r in others)
                other_hits = sum(r["hit_n"] for r in others)
                other_rate = other_hits / other_n if other_n else None
                for bucket in GAIN_BINS:
                    row = buckets[bucket]
                    table.append({
                        "target": target, "dimension": dimension, "stratum": stratum,
                        "gain_bucket": bucket, **row,
                        "other_gain_ranges_complete_n": other_n if bucket == "6-7%" else None,
                        "other_gain_ranges_hit_n": other_hits if bucket == "6-7%" else None,
                        "other_gain_ranges_rate": other_rate if bucket == "6-7%" else None,
                        "success_rate_delta_vs_other_ranges": (
                            row["rate"] - other_rate if bucket == "6-7%" and row["rate"] is not None and other_rate is not None else None),
                        "small_sample_flag": row["complete_n"] < MIN_N,
                        "quality_scope_note": ("Quality groups are assigned only to the 518-signal mature-D5 cohort; unclassified newer signals are excluded, not labeled NOT_FOUR or UNKNOWN."
                                               if dimension == "QUALITY_GROUP" else ""),
                    })
    return table, dates


def _mfe_statistics(detail_rows, gain_by_id, quality_by_id, market_by_id):
    augmented = []
    for row in detail_rows:
        key = _identity(row)
        if key not in gain_by_id:
            continue
        horizon = str(row.get("horizon", "")).upper()
        if horizon not in HORIZONS:
            continue
        # The saved detail file labels signals outside the mature quality cohort
        # as UNKNOWN. Reclassify from the authoritative quality mother table so
        # those rows are not confused with the four genuine UNKNOWN cases.
        quality = quality_by_id.get(key, "NOT_IN_MATURE_QUALITY_COHORT")
        market = market_by_id[key][1]
        augmented.append({**row, "gain_bucket": gain_by_id[key],
                          "quality_group": quality, "market_regime": market})
    rows_out = []
    for horizon in HORIZONS:
        for dimension in DIMENSIONS:
            selected_h = [r for r in augmented if str(r.get("horizon", "")).upper() == horizon]
            strata = sorted({r[dimension.lower()] if dimension != "ALL" else "ALL" for r in selected_h
                             if dimension != "QUALITY_GROUP" or r["quality_group"] in QUALITY_GROUPS})
            for stratum in strata:
                selected = [r for r in selected_h
                            if (r[dimension.lower()] if dimension != "ALL" else "ALL") == stratum]
                if dimension == "QUALITY_GROUP":
                    selected = [r for r in selected if r["quality_group"] in QUALITY_GROUPS]
                stats = {}
                for bucket in GAIN_BINS:
                    group = [r for r in selected if r["gain_bucket"] == bucket]
                    mfe = [_number(r.get("max_favorable_excursion_pct")) for r in group]
                    peak_day = [_number(r.get("peak_day")) for r in group]
                    pre = [_number(r.get("adverse_before_peak_pct")) for r in group]
                    giveback = [_number(r.get("giveback_from_mfe_pct")) for r in group]
                    efficiency = [v / max(d, 1) for v, d in zip(mfe, peak_day) if v is not None and d is not None]
                    stats[bucket] = {
                        "n": len(group), "dates_n": len({r.get("date") for r in group}),
                        "mfe_mean_pct": _mean_or_none(mfe), "mfe_median_pct": _median_or_none(mfe),
                        "mfe_p75_pct": _quantile(mfe, .75),
                        "peak_day_mean": _mean_or_none(peak_day), "peak_day_median": _median_or_none(peak_day),
                        "pre_peak_drawdown_mean_pct": _mean_or_none(pre),
                        "pre_peak_drawdown_median_pct": _median_or_none(pre),
                        "post_peak_giveback_mean_pct": _mean_or_none(giveback),
                        "post_peak_giveback_median_pct": _median_or_none(giveback),
                        "mfe_per_peak_observation_day_mean_pct": _mean_or_none(efficiency),
                    }
                non67 = [r for b, r in stats.items()
                         if b not in {"6-7%", "UNKNOWN"} and r["n"]]
                other_n = sum(r["n"] for r in non67)
                other_mean = (sum(r["mfe_mean_pct"] * r["n"] for r in non67 if r["mfe_mean_pct"] is not None)
                              / sum(r["n"] for r in non67 if r["mfe_mean_pct"] is not None)
                              if any(r["mfe_mean_pct"] is not None for r in non67) else None)
                for bucket in GAIN_BINS:
                    row = stats[bucket]
                    rows_out.append({"horizon": horizon, "dimension": dimension, "stratum": stratum,
                                     "gain_bucket": bucket, **row,
                                     "other_gain_ranges_n": other_n if bucket == "6-7%" else None,
                                     "other_gain_ranges_mfe_weighted_mean_pct": other_mean if bucket == "6-7%" else None,
                                     "mfe_mean_delta_vs_other_ranges_pct": (
                                         row["mfe_mean_pct"] - other_mean if bucket == "6-7%" and row["mfe_mean_pct"] is not None and other_mean is not None else None),
                                     "small_sample_flag": row["n"] < MIN_N,
                                     "quality_scope_note": ("Quality groups are assigned only to the 518-signal mature-D5 cohort; newer unclassified signals are excluded."
                                                            if dimension == "QUALITY_GROUP" else ""),
                                     "interpretation": "Ex-post MFE association; not realizable return, causal proof, or target recommendation."})
    return rows_out


def _date_concentration(daily_rows):
    daily_groups = defaultdict(list)
    for row in daily_rows:
        daily_groups[(row["target"], row["dimension"], row["stratum"])].append(row)
    output = []
    for (target, dimension, stratum), records in sorted(daily_groups.items()):
        hits = sum(int(r["hit_n"]) for r in records)
        ranked = sorted((int(r["hit_n"]) for r in records), reverse=True)
        n = sum(int(r["input_n"]) for r in records)
        output.append({"target": target, "dimension": dimension, "stratum": stratum,
                       "six_to_seven_input_n": n, "hit_n": hits,
                       "signal_dates_n": sum(int(r["input_n"]) > 0 for r in records),
                       "hit_dates_n": sum(int(r["hit_n"]) > 0 for r in records),
                       "top_date_hit_share": ranked[0] / hits if hits else None,
                       "top_3_dates_hit_share": sum(ranked[:3]) / hits if hits else None,
                       "small_sample_flag": n < MIN_N})
    return output


def _quantile(values, q):
    values = sorted(x for x in values if x is not None)
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    pos = (len(values) - 1) * q
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    return values[lo] + (values[hi] - values[lo]) * (pos - lo)


def _write_csv(path, rows):
    fields = list(dict.fromkeys(k for row in rows for k in row)) or ["empty"]
    with Path(path).open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def run(run_dir, base_study, root=ROOT_DEFAULT, market_helper=None, out=None):
    root, run_dir, base_study = Path(root), Path(run_dir), Path(base_study)
    helper = Path(market_helper) if market_helper else Path(__file__).with_name("quality_profit_target_research_v1.py")
    paths = {
        "all": run_dir / "01_signals" / "all_valid_signals.csv",
        "indicators": run_dir / "02_indicators" / "indicator_rebuild.csv",
        "mature": run_dir / "03_mature" / "mature_d5_signals.csv",
        "quality": run_dir / "04_quality" / "quality_advantage_mature_d5_signals.csv",
        "base_summary": base_study / "summary.json",
        "mfe_detail": base_study / "study2_per_signal_horizon_detail.csv",
        "market_json": root / "research" / "quality_v1" / "b_signal_research_v1.json",
        "class_py": root / "research" / "quality_v1" / "class_research_v2.py",
        "market_helper": helper,
    }
    missing = [f"{name}:{p}" for name, p in paths.items() if not p.exists()]
    if missing:
        raise RuntimeError("MISSING_INPUTS:" + ";".join(missing))
    summary = json.loads(paths["base_summary"].read_text(encoding="utf-8"))
    counts = summary.get("input_counts") or {}
    if summary.get("status") != "PASS" or summary.get("cutoff") != CUTOFF:
        raise RuntimeError("BASE_STUDY_NOT_PASS_OR_WRONG_CUTOFF")
    if (counts.get("all_valid") != 609 or counts.get("indicator_evaluated") != 601
            or counts.get("mature_d5") != 518):
        raise RuntimeError(f"BASE_STUDY_SAMPLE_MISMATCH:{counts}")
    all_rows = _read_csv(paths["all"])
    indicators = _read_csv(paths["indicators"])
    mature = _read_csv(paths["mature"])
    quality = _read_csv(paths["quality"])
    if (len(all_rows), len(indicators), len(mature), len(quality)) != (609, 609, 518, 518):
        raise RuntimeError("MOTHER_TABLE_ROW_COUNT_MISMATCH")
    all_ids = {_identity(r) for r in all_rows}
    if {_identity(r) for r in indicators} != all_ids:
        raise RuntimeError("INDICATOR_IDENTITY_SET_MISMATCH")
    mature_ids = {_identity(r) for r in mature}
    quality_ids = {_identity(r) for r in quality}
    if not mature_ids.issubset(all_ids) or quality_ids != mature_ids:
        raise RuntimeError("MATURE_QUALITY_IDENTITY_SET_MISMATCH")
    q_counts = Counter(str(r.get("quality_group") or "UNKNOWN").upper() for r in quality)
    if {k: q_counts.get(k, 0) for k in QUALITY_EXPECTED} != QUALITY_EXPECTED:
        raise RuntimeError(f"QUALITY_GROUP_COUNTS:{dict(q_counts)}")
    dates = [_identity(r)[0] for r in all_rows]
    if min(dates) != "2026-09-29" or max(dates) != CUTOFF:
        raise RuntimeError(f"SIGNAL_DATE_RANGE:{min(dates)}..{max(dates)}")
    evaluated = sum(str(r.get("rebuild_status", "")).upper() == "EVALUATED" for r in indicators)
    if evaluated != 601:
        raise RuntimeError(f"INDICATOR_EVALUATED_COUNT:{evaluated}")

    market_by_id, raw_market_counts = _market_assignments(all_rows, paths["market_json"],
                                                           paths["class_py"], paths["market_helper"])
    quality_by_id = {_identity(r): str(r.get("quality_group") or "UNKNOWN").upper() for r in quality}
    targets = _target_rows(all_rows, indicators, mature, quality_by_id, market_by_id)
    target_table, daily_rows = _target_statistics(targets)
    gain_by_id = {_identity(r): _gain_bucket(r.get("recognition_gain_pct")) for r in all_rows}
    mfe_rows = _mfe_statistics(_read_detail_csv(paths["mfe_detail"]), gain_by_id,
                               quality_by_id, market_by_id)
    out = Path(out) if out else root / "research" / "quality_exploratory_v1" / "gain_6_7_independence"
    if out.exists():
        raise RuntimeError(f"OUTPUT_EXISTS_REFUSE_OVERWRITE:{out}")
    out.mkdir(parents=True)
    _write_csv(out / "gain_6_7_target_comparison.csv", target_table)
    _write_csv(out / "gain_6_7_mfe_by_horizon.csv", mfe_rows)
    _write_csv(out / "gain_6_7_target_daily_concentration.csv", daily_rows)
    _write_csv(out / "gain_6_7_date_concentration.csv", _date_concentration(daily_rows))
    qmarket = []
    for quality_group in QUALITY_GROUPS:
        qids = [key for key, value in quality_by_id.items() if value == quality_group]
        for regime in MARKET_GROUPS:
            selected = [key for key in qids if market_by_id[key][1] == regime]
            qmarket.append({"quality_group": quality_group, "market_regime": regime,
                            "n_signals": len(selected), "n_dates": len({k[0] for k in selected}),
                            "six_to_seven_n": sum(gain_by_id[k] == "6-7%" for k in selected),
                            "market_source_unknown_n": sum(bool(market_by_id[k][2]) for k in selected),
                            "quality_unknown_note": "UNKNOWN remains separate; never included in NOT_FOUR."})
    _write_csv(out / "gain_6_7_quality_market_counts.csv", qmarket)
    concentrated = [r for r in target_table if r["gain_bucket"] == "6-7%" and r["dimension"] == "ALL"]
    result = {
        "status": "PASS", "cutoff": CUTOFF, "base_study": str(base_study),
        "input_counts": {"all_valid": len(all_rows), "indicator_rows": len(indicators),
                         "indicator_evaluated": evaluated, "mature_d5": len(mature),
                         "quality_groups": dict(q_counts), "signal_date_min": min(dates), "signal_date_max": max(dates)},
        "raw_market_label_counts": raw_market_counts,
        "market_regime_counts": dict(Counter(v[1] for v in market_by_id.values())),
        "market_mapping_unknown_reasons": dict(Counter(v[2] for v in market_by_id.values() if v[2])),
        "six_to_seven_target_summary": concentrated,
        "base_mfe_input": str(paths["mfe_detail"]),
        "maturity_policy": "Target rates use HIT/NOT_HIT only; censored/unknown rows are shown in denominators. MFE horizons use existing per-signal detail and each horizon's valid mature rows.",
        "quality_policy": "Quality stratification is limited to the existing 518 mature-D5 classifications. Newer unclassified signals are not relabeled UNKNOWN or NOT_FOUR.",
        "interpretation_warning": "Stratified associations are observational, may overlap across dimensions, and do not establish causality. MFE is ex-post and not an executable return.",
        "outputs": [p.name for p in sorted(out.iterdir())],
    }
    (out / "summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("6-7% independence study completed")
    print(f"cutoff={CUTOFF}; source cohorts={result['input_counts']}")
    print(f"market regimes={result['market_regime_counts']}; mapping unknown={result['market_mapping_unknown_reasons']}")
    print("target | dimension | stratum | 6-7 complete/hit/rate | other complete/hit/rate | delta")
    for row in target_table:
        if row["gain_bucket"] == "6-7%":
            print(f"{row['target']} | {row['dimension']} | {row['stratum']} | "
                  f"{row['complete_n']}/{row['hit_n']}/{row['rate']} | "
                  f"{row['other_gain_ranges_complete_n']}/{row['other_gain_ranges_hit_n']}/{row['other_gain_ranges_rate']} | "
                  f"{row['success_rate_delta_vs_other_ranges']}")
    print(f"permanent_output={out}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(ROOT_DEFAULT))
    parser.add_argument("--run-dir", default=str(RUN_DEFAULT))
    parser.add_argument("--base-study", required=True)
    parser.add_argument("--market-helper", default=str(Path(__file__).with_name("quality_profit_target_research_v1.py")))
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    try:
        run(args.run_dir, args.base_study, args.root, args.market_helper, args.out)
    except Exception as exc:
        raise SystemExit(f"STOP: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()
