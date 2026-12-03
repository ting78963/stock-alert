"""Classify mature D5 signals with the pinned formal quality_v1 function.

Performance outcomes are copied unchanged from mature_d5_signals.csv. This
script only joins F15/prior daily inputs and calls assess_quality().
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from statistics import mean, median

ROOT = Path("/var/data/stock-alert")
BASE = Path("/tmp/quality_exploratory_v1")
DEFAULT_INPUT = BASE / "mature_d5" / "mature_d5_signals.csv"
DEFAULT_F15 = ROOT / "f15_eod" / "trajectory_v1"
DEFAULT_DB = ROOT / "shared_history_stage_v1.sqlite3"
OUT = BASE / "quality_advantage_mature_d5_v1"
EXPECTED_INPUT_N = 518
QUALITY_SOURCE_COMMIT = "d9d6ec8546d2198f526e2a589434e21a257c09d4"
QUALITY_SOURCE_GIT_BLOB = "cc8dfdc4b344b8368f132a74b3fa70b40ae0881e"
DEPENDENCY_BLOBS = {
    "line_indicator_calculations_v1.py": "0c3ce6084ba580290f399db281b28d27734e354f",
    "line_indicator_partial_day_v1.py": "74c74c32a86ddcf33e87741c52108c479c581d16",
}


def _minute(value):
    return str(value or "")[:5]


def _key(row):
    return (str(row.get("date", ""))[:10],
            str(row.get("stock_id", "")).zfill(4),
            str(row.get("signal_type", "")).upper(),
            _minute(row.get("recognition_time")))


def _record_key(record):
    ident = record.get("identity") or {}
    return (str(ident.get("date", ""))[:10],
            str(ident.get("stock_id", "")).zfill(4),
            str(ident.get("signal_class", "")).upper(),
            _minute(ident.get("recognition_time")))


def _connect_readonly(path):
    path = Path(path)
    if not path.is_file():
        raise RuntimeError(f"missing SQLite database: {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


def _git_blob_sha(data):
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


def _load_formal_assessor(module_path, expected_blob_sha=QUALITY_SOURCE_GIT_BLOB,
                          project_root="/opt/render/project/src"):
    path = Path(module_path)
    if not path.is_file():
        raise RuntimeError(f"formal quality module missing: {path}")
    actual = _git_blob_sha(path.read_bytes())
    if actual != expected_blob_sha:
        raise RuntimeError(f"FORMAL_QUALITY_SOURCE_MISMATCH expected={expected_blob_sha} actual={actual}")
    module_dir = str(path.parent.resolve())
    if module_dir not in sys.path:
        sys.path.insert(0, module_dir)
    root = str(Path(project_root).resolve())
    if root not in sys.path:
        sys.path.insert(1 if sys.path and sys.path[0] == module_dir else 0, root)
    for filename, expected in DEPENDENCY_BLOBS.items():
        dependency = path.parent / filename
        if not dependency.is_file():
            raise RuntimeError(f"FORMAL_QUALITY_DEPENDENCY_MISSING {filename}")
        actual_dependency = _git_blob_sha(dependency.read_bytes())
        if actual_dependency != expected:
            raise RuntimeError(f"FORMAL_QUALITY_DEPENDENCY_MISMATCH {filename} expected={expected} actual={actual_dependency}")
    name = "_pinned_line_quality_hint_v1"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load pinned formal quality module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assessor = getattr(module, "assess_quality", None)
    if not callable(assessor):
        raise RuntimeError("pinned formal quality module has no assess_quality")
    return assessor, actual


def _read_f15(root, key):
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


def _prior_daily(conn, symbol, day, limit=260):
    rows = conn.execute(
        "SELECT day,open,high,low,close FROM daily_ohlcv "
        "WHERE symbol=? AND day<? ORDER BY day DESC LIMIT ?",
        (symbol, day, limit),
    ).fetchall()
    rows.reverse()
    output = []
    for row in rows:
        try:
            candle = {"date": str(row[0])[:10], "open": float(row[1]),
                      "high": float(row[2]), "low": float(row[3]),
                      "close": float(row[4])}
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(candle[k]) and candle[k] > 0
                   for k in ("open", "high", "low", "close")):
            return None
        if candle["high"] < max(candle["open"], candle["close"]):
            return None
        if candle["low"] > min(candle["open"], candle["close"]):
            return None
        output.append(candle)
    return output


def _classify(result):
    status = str(result.get("status") or "UNKNOWN").upper()
    if status != "EVALUATED":
        return "UNKNOWN", status, result.get("reason") or "QUALITY_RESULT_NOT_EVALUATED"
    core = result.get("core")
    six = result.get("six_advantage")
    if not isinstance(core, bool) or not isinstance(six, bool) or (six and not core):
        return "UNKNOWN", "INVALID_RESULT", "QUALITY_RESULT_INCONSISTENT"
    if six:
        return "SIX", status, ""
    if core:
        return "PURE_FOUR", status, ""
    return "NOT_FOUR", status, ""


def _float(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _bool(value):
    return str(value).strip().lower() in {"true", "1", "yes"}


def _summarize(rows):
    out = {"n_signals": len(rows)}
    for prefix, label in (("hit_10pct_d3", "d3_10pct"),
                          ("hit_20pct_d5", "d5_20pct")):
        statuses = [str(r.get(f"{prefix}_status") or "UNKNOWN").upper() for r in rows]
        valid = sum(s in {"HIT", "NOT_HIT"} for s in statuses)
        hits = sum(s == "HIT" for s in statuses)
        hit_days = [_float(r.get(f"{prefix}_days_after_signal"))
                    for r, status in zip(rows, statuses) if status == "HIT"]
        hit_days = [d for d in hit_days if d is not None]
        out[f"{label}_hits"] = hits
        out[f"{label}_valid_n"] = valid
        out[f"{label}_rate"] = hits / valid if valid else None
        out[f"{label}_unknown_n"] = sum(s == "UNKNOWN" for s in statuses)
        out[f"{label}_censored_n"] = sum(s == "CENSORED" for s in statuses)
        out[f"{label}_hit_days_n"] = len(hit_days)
        out[f"{label}_hit_days_median"] = median(hit_days) if hit_days else None

    mae = [_float(r.get("d5_full_mae_pct")) for r in rows]
    mae = [v for v in mae if v is not None]
    close = [_float(r.get("d5_close_return_pct")) for r in rows]
    close = [v for v in close if v is not None]
    n5 = sum(_bool(r.get("d5_fell_5pct")) for r in rows if _float(r.get("d5_full_mae_pct")) is not None)
    n10 = sum(_bool(r.get("d5_fell_10pct")) for r in rows if _float(r.get("d5_full_mae_pct")) is not None)
    out.update({
        "d5_mae_valid_n": len(mae),
        "d5_mae_mean_pct": mean(mae) if mae else None,
        "d5_mae_median_pct": median(mae) if mae else None,
        "d5_fell_5pct_n": n5,
        "d5_fell_5pct_rate": n5 / len(mae) if mae else None,
        "d5_fell_10pct_n": n10,
        "d5_fell_10pct_rate": n10 / len(mae) if mae else None,
        "d5_close_valid_n": len(close),
        "d5_close_mean_pct": mean(close) if close else None,
        "d5_close_median_pct": median(close) if close else None,
    })
    return out


def _summary_rows(classified):
    all_rows = list(classified)
    four = [r for r in all_rows if r["quality_group"] in {"PURE_FOUR", "SIX"}]
    groups = [
        ("ALL", all_rows),
        ("FOUR_CORE_INCLUDING_SIX", four),
        ("PURE_FOUR_EXCLUDING_SIX", [r for r in all_rows if r["quality_group"] == "PURE_FOUR"]),
        ("SIX", [r for r in all_rows if r["quality_group"] == "SIX"]),
        ("NOT_FOUR_EVALUATED_ONLY", [r for r in all_rows if r["quality_group"] == "NOT_FOUR"]),
        ("UNKNOWN", [r for r in all_rows if r["quality_group"] == "UNKNOWN"]),
    ]
    return [{"group": label, **_summarize(rows)} for label, rows in groups]


def _write_csv(path, rows):
    fields = sorted({key for row in rows for key in row})
    with Path(path).open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _fmt_rate(hits, n, rate):
    return f"{hits}/{n} {rate:.1%}" if rate is not None else f"{hits}/{n} n/a"


def _fmt(value):
    return f"{value:.2f}" if value is not None else "n/a"


def run(input_csv=DEFAULT_INPUT, f15_root=DEFAULT_F15, db_path=DEFAULT_DB,
        quality_module=Path("/opt/render/project/src/line_quality_hint_v1.py"),
        out=OUT, expected_count=EXPECTED_INPUT_N, assessor=None,
        project_root="/opt/render/project/src"):
    input_csv, f15_root, db_path, quality_module, out = map(
        Path, (input_csv, f15_root, db_path, quality_module, out))
    for path in (input_csv, f15_root, db_path):
        if not path.exists():
            raise RuntimeError(f"STOP_MISSING_SOURCE {path}")
    if assessor is None:
        assessor, source_blob = _load_formal_assessor(quality_module,
                                                       project_root=project_root)
    else:
        source_blob = "TEST_INJECTED"

    with input_csv.open(newline="", encoding="utf-8-sig") as handle:
        source_rows = list(csv.DictReader(handle))
    if expected_count is not None and len(source_rows) != expected_count:
        raise RuntimeError(f"STOP_INPUT_COUNT expected={expected_count} actual={len(source_rows)}")
    keys = [_key(row) for row in source_rows]
    if any(not all(key) for key in keys) or len(keys) != len(set(keys)):
        raise RuntimeError("STOP_INVALID_OR_DUPLICATE_MATURE_IDENTITY")

    # Preserve D5 performance fields as provided; this stage classifies quality only.
    required_outcomes = ("hit_10pct_d3_status", "hit_20pct_d5_status",
                         "d5_full_mae_pct", "d5_fell_5pct", "d5_fell_10pct",
                         "d5_close_return_pct")
    missing = [field for field in required_outcomes
               if any(field not in row for row in source_rows)]
    if missing:
        raise RuntimeError("STOP_MATURE_D5_COLUMNS_MISSING " + ",".join(missing))

    conn = _connect_readonly(db_path)
    counts = Counter()
    classified = []
    try:
        for row, key in zip(source_rows, keys):
            record, reason = _read_f15(f15_root, key)
            if record is None:
                result = {"status": "UNKNOWN", "reason": reason}
            else:
                day, symbol, _, recognition = key
                history = _prior_daily(conn, symbol, day)
                if history is None:
                    result = {"status": "UNKNOWN", "reason": "INVALID_COMPLETED_DAILY_HISTORY"}
                else:
                    minutes = record.get("trajectory_raw_1m")
                    if not isinstance(minutes, list):
                        result = {"status": "UNKNOWN", "reason": "F15_MINUTE_ROWS_MISSING"}
                    else:
                        result = assessor(history, minutes, day, recognition)
            group, status, quality_reason = _classify(result or {})
            counts[group] += 1
            enriched = dict(row)
            enriched.update({
                "quality_status": status,
                "quality_group": group,
                "quality_reason": quality_reason,
                "quality_core": result.get("core") if status == "EVALUATED" else "",
                "quality_six_advantage": result.get("six_advantage") if status == "EVALUATED" else "",
            })
            # Preserve audit inputs reported by the official evaluator, if available.
            inputs = result.get("inputs") or {}
            for field in ("recognition_price", "gain_pct", "osc", "osc_delta",
                          "weekly_up", "daily_100ma_pressure", "weekly_20ma_pressure"):
                if field in inputs:
                    enriched[f"quality_{field}"] = inputs[field]
            classified.append(enriched)
    finally:
        conn.close()

    summaries = _summary_rows(classified)
    out.mkdir(parents=True, exist_ok=True)
    _write_csv(out / "quality_advantage_mature_d5_signals.csv", classified)
    _write_csv(out / "quality_advantage_mature_d5_summary.csv", summaries)
    summary = {
        "status": "PASS", "input_mature_d5_n": len(source_rows),
        "quality_group_counts": {key: counts.get(key, 0) for key in
                                  ("PURE_FOUR", "SIX", "NOT_FOUR", "UNKNOWN")},
        "quality_source_commit": QUALITY_SOURCE_COMMIT,
        "quality_source_git_blob_sha": source_blob,
        "performance_source": "mature_d5_signals.csv copied unchanged; no performance recomputation",
        "groups": summaries,
        "outputs": {"signals": str(out / "quality_advantage_mature_d5_signals.csv"),
                    "summary": str(out / "quality_advantage_mature_d5_summary.csv"),
                    "summary_json": str(out / "quality_advantage_mature_d5_summary.json")},
    }
    (out / "quality_advantage_mature_d5_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"INPUT mature D5={len(classified)} | four={counts.get('PURE_FOUR', 0) + counts.get('SIX', 0)} "
          f"(pure={counts.get('PURE_FOUR', 0)}, six={counts.get('SIX', 0)}) | "
          f"not-four={counts.get('NOT_FOUR', 0)} | UNKNOWN={counts.get('UNKNOWN', 0)} | "
          f"quality_blob={source_blob}")
    print("GROUP | N | D3 +10 hit/valid | D5 +20 hit/valid | hit-days median D3/D5 | "
          "D5 MAE mean/median (n) | down5/down10 | D5 close mean/median (n)")
    for item in summaries:
        print(f"{item['group']} | {item['n_signals']} | "
              f"{_fmt_rate(item['d3_10pct_hits'], item['d3_10pct_valid_n'], item['d3_10pct_rate'])} "
              f"U{item['d3_10pct_unknown_n']}/C{item['d3_10pct_censored_n']} | "
              f"{_fmt_rate(item['d5_20pct_hits'], item['d5_20pct_valid_n'], item['d5_20pct_rate'])} "
              f"U{item['d5_20pct_unknown_n']}/C{item['d5_20pct_censored_n']} | "
              f"{_fmt(item['d3_10pct_hit_days_median'])}(n={item['d3_10pct_hit_days_n']})/"
              f"{_fmt(item['d5_20pct_hit_days_median'])}(n={item['d5_20pct_hit_days_n']}) | "
              f"{_fmt(item['d5_mae_mean_pct'])}/{_fmt(item['d5_mae_median_pct'])} (n={item['d5_mae_valid_n']}) | "
              f"{item['d5_fell_5pct_n']}/{item['d5_mae_valid_n']} "
              f"{_fmt(item['d5_fell_5pct_rate'])}/"
              f"{item['d5_fell_10pct_n']}/{item['d5_mae_valid_n']} "
              f"{_fmt(item['d5_fell_10pct_rate'])} | "
              f"{_fmt(item['d5_close_mean_pct'])}/{_fmt(item['d5_close_median_pct'])} "
              f"(n={item['d5_close_valid_n']})")
    print(f"outputs={out}; performance columns preserved")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", default=str(DEFAULT_INPUT))
    parser.add_argument("--f15-root", default=str(DEFAULT_F15))
    parser.add_argument("--db-path", default=str(DEFAULT_DB))
    parser.add_argument("--quality-module", default="/opt/render/project/src/line_quality_hint_v1.py")
    parser.add_argument("--project-root", default="/opt/render/project/src")
    parser.add_argument("--out", default=str(OUT))
    parser.add_argument("--expected-count", type=int, default=EXPECTED_INPUT_N)
    args = parser.parse_args()
    try:
        run(args.input, args.f15_root, args.db_path, args.quality_module,
            args.out, args.expected_count, project_root=args.project_root)
    except Exception as exc:
        raise SystemExit(f"STOP: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    main()

