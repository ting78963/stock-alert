"""GitHub Actions producer entry point; real mode requires explicit inputs.

No command runs at import time. Synthetic mode is the only mode used by the
research workflow. Provider mode is deliberately not executed in this phase.
"""
from __future__ import annotations

import argparse
from datetime import date
import json
import os
from pathlib import Path
import sqlite3
import sys

from research.month_revenue_daily_v1 import (
    _create_schema, _recompute_symbol, _upsert, target_period_for_day,
    create_snapshot_archive, run_incremental, validate_symbols,
)
from research.month_revenue_pilot_v1 import _get_rows, parse_provider_rows
from research.f10_roster_publish_v1 import load_roster_file


def make_synthetic_db(db_path: str | Path, symbols: list[str], target_period: str) -> None:
    """Create clearly synthetic rows solely for Artifact/SQLite integration tests."""
    year, month = (int(part) for part in target_period.split("-", 1))
    idx = year * 12 + month - 1
    periods = [idx - offset for offset in range(12, -1, -1)]
    rows_by_symbol = []
    for n, sid in enumerate(symbols):
        rows = []
        for p in periods:
            y, m0 = divmod(p, 12)
            m = m0 + 1
            next_y, next_m = (y + 1, 1) if m == 12 else (y, m + 1)
            revenue = float(1000 + n * 3 + (p % 17) * 10)
            rows.append({"date": f"{next_y:04d}-{next_m:02d}-01", "stock_id": sid,
                         "revenue_year": y, "revenue_month": m,
                         "revenue": revenue, "create_time": "SYNTHETIC"})
        normalized, _ = parse_provider_rows(sid, rows)
        rows_by_symbol.extend(normalized)
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(path)) as conn:
        _create_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        _upsert(conn, rows_by_symbol)
        for sid in symbols:
            _recompute_symbol(conn, sid)
        conn.commit()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols-file", required=True)
    parser.add_argument("--db", required=True, help="Actions-local staging SQLite")
    parser.add_argument("--artifact-output", required=True)
    parser.add_argument("--as-of-date", required=True)
    parser.add_argument("--target-period", default="auto")
    parser.add_argument("--mode", choices=("synthetic", "provider"), required=True)
    parser.add_argument("--update-mode", choices=("pending", "correction"), default="pending")
    parser.add_argument("--max-requests", type=int, default=250)
    parser.add_argument("--correction-months", type=int, default=12)
    args = parser.parse_args(argv)
    try:
        date.fromisoformat(args.as_of_date)
        target_period = (target_period_for_day(args.as_of_date)
                         if args.target_period == "auto" else args.target_period)
        roster_doc = json.loads(Path(args.symbols_file).read_text(encoding="utf-8"))
        if set(roster_doc) == {"data_date", "symbols", "symbols_sha256"}:
            symbols = load_roster_file(args.symbols_file, args.as_of_date)
        elif args.mode == "provider":
            raise ValueError("dated_f10_roster_required")
        else:
            # Backward compatible for local synthetic fixtures; real provider
            # mode must use the dated, hash-verified dynamic F10 roster.
            symbols = validate_symbols(roster_doc["symbols"])
        summary = {"source": "SYNTHETIC", "updated_symbols": [], "pending_symbols": [], "failed_symbols": []}
        if args.mode == "synthetic":
            make_synthetic_db(args.db, symbols, target_period)
            summary.update(updated_symbols=symbols)
            data_class = "SYNTHETIC_ONLY"
        else:
            if not Path(args.db).is_file():
                from research.month_revenue_artifact_v1 import restore_latest_staging_db
                token = os.environ.get("GITHUB_TOKEN", "").strip()
                repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
                previous = os.environ.get("MONTH_REVENUE_ARTIFACT_NAME", "month-revenue-daily-v1")
                if not token or not repo:
                    raise ValueError("previous_snapshot_restore_configuration_missing")
                restore_latest_staging_db(args.db, repo, previous, token, branch="main")
            if not Path(args.db).is_file():
                raise ValueError("staging_snapshot_required_for_incremental_mode")
            token = os.environ.get("FINMIND_TOKEN", "").strip()
            if not token:
                raise ValueError("provider_credential_missing")
            summary = run_incremental(args.db, symbols, target_period, _get_rows,
                                      token=token, max_requests=args.max_requests,
                                      mode=args.update_mode, correction_months=args.correction_months,
                                      as_of_date=args.as_of_date)
            data_class = "PROVIDER_SNAPSHOT"
        manifest = create_snapshot_archive(
            args.db, args.artifact_output, symbols, target_period=target_period,
            # manifest period is fixed from the date once, and is shared by
            # provider queries, resume state and Render validation.
            as_of_date=args.as_of_date, data_class=data_class, update_summary=summary)
        print(json.dumps({"status": summary.get("status", "PASS"), "mode": args.mode,
                          "data_class": data_class, "symbols": len(symbols),
                          "updated": len(summary.get("updated_symbols", [])),
                          "pending": len(summary.get("pending_symbols", [])),
                          "failed": len(summary.get("failed_symbols", [])),
                          "requests": int(summary.get("requests", 0)),
                          "artifact_bytes": Path(args.artifact_output).stat().st_size,
                          "database_bytes": Path(args.db).stat().st_size,
                          "f10_symbols_sha256": manifest["f10_symbols_sha256"]},
                         sort_keys=True))
        # A partial snapshot is still useful: per-symbol commits survive, and
        # Render displays PARTIAL rather than treating missing values as zero.
        # Authentication/HTTP errors remain visible in the summary and stop
        # this run's provider loop; they never invalidate old local rows.
        return 0
    except Exception as exc:
        # Sanitize provider, credential, path, and upstream exception details.
        code = getattr(exc, "code", "") or type(exc).__name__
        print(json.dumps({"status": "STOPPED", "stage": "producer", "reason": code}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
