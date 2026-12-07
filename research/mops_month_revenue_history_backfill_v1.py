"""Resumable, rate-limited monthly MOPS history backfill (isolated research).

The implementation reuses the existing MOPS CSV parser, SQLite schema,
atomic month merge, provenance and persistent request limiter. It does not
enable archive automation: the caller must explicitly confirm permission for
the specific historical archive route before any HTTP request is made.
"""
from __future__ import annotations

import argparse
import csv
from datetime import date
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import time
from contextlib import closing
from typing import Callable

from research.mops_month_revenue_v1 import (
    MopsRevenueError,
    _decode_csv,
    _ensure_candidate_schema,
    _has_month_source,
    _reserve_archive_request,
    archive_csv_url,
    fetch_archive_csv,
    merge_market_month,
    normalize_period,
    parse_mops_csv,
)

MARKETS = ("sii", "otc")
DEFAULT_MAX_REQUESTS = 12
MAX_REQUESTS_PER_BATCH = 12
MAX_RETRIES = 2
RUN_WINDOW_SECONDS = 18 * 60


def period_range(start_period: str, end_period: str) -> list[str]:
    start = normalize_period(start_period)
    end = normalize_period(end_period)
    sy, sm = map(int, start.split("-"))
    ey, em = map(int, end.split("-"))
    first, last = sy * 12 + sm - 1, ey * 12 + em - 1
    if last < first:
        raise MopsRevenueError("invalid_period_range")
    return [f"{idx // 12:04d}-{idx % 12 + 1:02d}"
            for idx in range(first, last + 1)]


def _source_symbols(raw: bytes | str, period: str) -> list[str]:
    """Discover all numeric company IDs in one board/month source.

    This intentionally does not filter against today's F10 roster: historical
    rows for symbols which later changed boards remain available, while each
    month's two board files contribute to the same stock_id/period key.
    """
    text = _decode_csv(raw)
    reader = csv.reader(io.StringIO(text))
    header: list[str] | None = None
    symbol_index = period_index = -1
    symbols: list[str] = []
    seen: set[str] = set()
    wanted = normalize_period(period)
    for row in reader:
        normalized = [str(cell).strip().lstrip("\ufeff") for cell in row]
        if "���q�N��" in normalized and "��Ʀ~��" in normalized:
            header = normalized
            symbol_index = normalized.index("���q�N��")
            period_index = normalized.index("��Ʀ~��")
            continue
        if header is None or not row:
            continue
        if len(row) < len(header):
            if any(str(cell).strip() for cell in row):
                raise MopsRevenueError("malformed_csv_row")
            continue
        sid = str(row[symbol_index]).strip()
        # Source footers/notes are not company records.
        if not sid.isdigit():
            continue
        actual = normalize_period(row[period_index])
        if actual != wanted:
            raise MopsRevenueError("csv_period_mismatch")
        if sid in seen:
            raise MopsRevenueError("duplicate_stock_period")
        seen.add(sid)
        symbols.append(sid)
    if header is None:
        raise MopsRevenueError("csv_header_missing")
    if not symbols:
        raise MopsRevenueError("archive_market_period_empty")
    return symbols


def parse_archive_market_month(raw: bytes | str, *, period: str, market: str,
                               retrieved_on: str, source_url: str) -> dict:
    """Validate and parse a full board/month file without current-roster loss."""
    normalized_period = normalize_period(period)
    try:
        date.fromisoformat(retrieved_on)
    except (TypeError, ValueError):
        raise MopsRevenueError("invalid_retrieval_date") from None
    symbols = _source_symbols(raw, normalized_period)
    parsed = parse_mops_csv(
        raw, expected_period=normalized_period, symbols=symbols, market=market,
        retrieved_on=retrieved_on, source_url=source_url, mark_first_observed=False,
    )
    parsed["source_symbol_count"] = len(symbols)
    parsed["source_missing_revenue_count"] = parsed["missing_count"]
    # A structurally valid source file can contain rows with absent revenue;
    # those remain absent/NULL rather than being converted to zero.
    parsed["all_market_source"] = True
    parsed["source"] = "MOPS_T21_CSV"
    raw_bytes = raw if isinstance(raw, bytes) else raw.encode("utf-8")
    parsed["sha256"] = hashlib.sha256(raw_bytes).hexdigest()
    return parsed


def _init_backfill_tables(db_path: str | Path) -> None:
    path = Path(db_path)
    if not path.is_file():
        raise MopsRevenueError("existing_history_database_missing")
    try:
        with closing(sqlite3.connect(str(path), timeout=10)) as conn:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "stock_month_revenue" not in tables:
                raise MopsRevenueError("existing_history_schema_missing")
            _ensure_candidate_schema(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS mops_historical_backfill_failure(
              revenue_year INTEGER NOT NULL,revenue_month INTEGER NOT NULL,
              market TEXT NOT NULL CHECK(market IN ('sii','otc')),
              attempts INTEGER NOT NULL,last_attempt_on TEXT NOT NULL,
              reason_code TEXT NOT NULL,
              PRIMARY KEY(revenue_year,revenue_month,market))""")
            conn.commit()
    except MopsRevenueError:
        raise
    except (OSError, sqlite3.Error):
        raise MopsRevenueError("history_schema_initialize_failed") from None


def _record_failure(db_path: str | Path, period: str, market: str,
                    retrieved_on: str, reason: str) -> None:
    year, month = map(int, normalize_period(period).split("-"))
    # Only known sanitized error codes may be persisted.
    safe_reason = reason if reason.replace("_", "").isalnum() and len(reason) <= 80 else "source_failure"
    with closing(sqlite3.connect(str(db_path), timeout=10)) as conn:
        conn.execute("""INSERT INTO mops_historical_backfill_failure
          (revenue_year,revenue_month,market,attempts,last_attempt_on,reason_code)
          VALUES(?,?,?,?,?,?) ON CONFLICT(revenue_year,revenue_month,market) DO UPDATE SET
          attempts=mops_historical_backfill_failure.attempts+1,
          last_attempt_on=excluded.last_attempt_on,reason_code=excluded.reason_code""",
          (year, month, market, 1, retrieved_on, safe_reason))
        conn.commit()


def _clear_failure(db_path: str | Path, period: str, market: str) -> None:
    year, month = map(int, normalize_period(period).split("-"))
    with closing(sqlite3.connect(str(db_path), timeout=10)) as conn:
        conn.execute("DELETE FROM mops_historical_backfill_failure "
                     "WHERE revenue_year=? AND revenue_month=? AND market=?",
                     (year, month, market))
        conn.commit()


def run_batch(db_path: str | Path, start_period: str, end_period: str, *,
              retrieved_on: str, max_requests: int = DEFAULT_MAX_REQUESTS,
              permission_confirmed: bool = False, fetcher: Callable | None = None,
              now_fn=time.time, sleep_fn=time.sleep,
              disk_reserve_bytes: int | None = None) -> dict:
    """Process a bounded number of board/month requests, checkpointing each.

    A successful board/month is never fetched again in normal resume mode.
    A failed source is retried at most twice in this invocation, then recorded
    for a later manual batch. HTTP 401/403/429 and permission failures stop the
    batch immediately. The caller controls batches; default is 12 requests,
    paced by the existing persistent 60/hour and one-request/minute limiter.
    """
    if not 1 <= max_requests <= MAX_REQUESTS_PER_BATCH:
        raise MopsRevenueError("batch_request_limit_out_of_range")
    try:
        date.fromisoformat(retrieved_on)
    except (TypeError, ValueError):
        raise MopsRevenueError("invalid_retrieval_date") from None
    periods = period_range(start_period, end_period)
    started = float(now_fn())
    # Validate the explicit permission gate before even adding checkpoint
    # tables to the existing history database.
    try:
        for market in MARKETS:
            archive_csv_url(market, periods[0], permission_confirmed=permission_confirmed)
    except MopsRevenueError as exc:
        return {"status": "STOPPED", "reason": exc.args[0],
                "requested_range": [periods[0], periods[-1]],
                "requests_used": 0, "max_requests": max_requests,
                "source_status_rows": None, "history_rows": None,
                "database_bytes": None, "completed_this_batch": [],
                "skipped": [], "attempted": [], "failed": [],
                "remaining_periods": periods,
                "elapsed_seconds": round(float(now_fn()) - started, 3)}
    _init_backfill_tables(db_path)
    fetcher = fetcher or (lambda market, period, permission_confirmed: fetch_archive_csv(
        market, period, permission_confirmed=permission_confirmed))
    requests = 0
    attempted: list[dict] = []
    completed: list[str] = []
    skipped: list[dict] = []
    failed: list[dict] = []
    stopped_reason = None

    for period in periods:
        if requests >= max_requests:
            break
        month_ok = True
        for market in MARKETS:
            if requests >= max_requests:
                month_ok = False
                break
            # Exercise the permission gate before reserving quota or sending HTTP.
            try:
                url = archive_csv_url(market, period,
                                      permission_confirmed=permission_confirmed)
            except MopsRevenueError as exc:
                stopped_reason = exc.args[0]
                month_ok = False
                break
            with closing(sqlite3.connect(str(db_path), timeout=10)) as conn:
                if _has_month_source(conn, period, market):
                    skipped.append({"period": period, "market": market,
                                    "reason": "source_already_complete"})
                    continue
            accepted = False
            for attempt in range(1, MAX_RETRIES + 1):
                if requests >= max_requests:
                    month_ok = False
                    break
                if float(now_fn()) - started >= RUN_WINDOW_SECONDS:
                    stopped_reason = "batch_time_budget_reached"
                    month_ok = False
                    break
                try:
                    with closing(sqlite3.connect(str(db_path), timeout=10)) as conn:
                        _reserve_archive_request(
                            conn, market, period, now_fn=now_fn, sleep_fn=sleep_fn,
                            max_wait_seconds=65,
                        )
                    requests += 1
                    response = fetcher(market, period, permission_confirmed)
                    if isinstance(response, tuple):
                        raw, response_url = response
                    else:
                        raw, response_url = response, url
                    if not isinstance(raw, (bytes, str)):
                        raise MopsRevenueError("invalid_archive_response")
                    parsed = parse_archive_market_month(
                        raw, period=period, market=market,
                        retrieved_on=retrieved_on, source_url=response_url,
                    )
                    kwargs = {"estimated_growth_bytes": 0}
                    if disk_reserve_bytes is not None:
                        kwargs["reserve_bytes"] = disk_reserve_bytes
                    merged = merge_market_month(db_path, parsed, **kwargs)
                    _clear_failure(db_path, period, market)
                    attempted.append({"period": period, "market": market,
                                      "status": "PASS", "rows": merged["rows_upserted"],
                                      "source_symbols": parsed["source_symbol_count"],
                                      "missing_revenue_rows": parsed["source_missing_revenue_count"]})
                    accepted = True
                    break
                except Exception as exc:
                    reason = (exc.args[0] if isinstance(exc, MopsRevenueError) and exc.args
                              else "unexpected_source_or_merge_failure")
                    _record_failure(db_path, period, market, retrieved_on, str(reason))
                    if reason in {"mops_http_401", "mops_http_403", "mops_http_429",
                                  "historical_archive_automation_not_confirmed"}:
                        stopped_reason = str(reason)
                        month_ok = False
                        break
                    if attempt == MAX_RETRIES:
                        failed.append({"period": period, "market": market,
                                       "reason": str(reason)})
                        month_ok = False
            if stopped_reason:
                break
            if not accepted and not any(x.get("period") == period and x.get("market") == market
                                        for x in skipped):
                month_ok = False
        if stopped_reason:
            break
        if month_ok:
            completed.append(period)
        if requests >= max_requests:
            break

    with closing(sqlite3.connect(str(db_path), timeout=10)) as conn:
        _ensure_candidate_schema(conn)
        source_count = conn.execute("SELECT COUNT(*) FROM mops_month_source_status").fetchone()[0]
        row_count = conn.execute("SELECT COUNT(*) FROM stock_month_revenue").fetchone()[0]
        db_bytes = Path(db_path).stat().st_size
    remaining = []
    for period in periods:
        with closing(sqlite3.connect(str(db_path), timeout=10)) as conn:
            if not all(_has_month_source(conn, period, market) for market in MARKETS):
                remaining.append(period)
    if stopped_reason:
        status = "STOPPED"
    elif failed:
        status = "PARTIAL"
    elif remaining:
        status = "BATCH_PASS"
    else:
        status = "PASS"
    return {"status": status, "reason": stopped_reason,
            "requested_range": [periods[0], periods[-1]],
            "requests_used": requests, "max_requests": max_requests,
            "source_status_rows": source_count, "history_rows": row_count,
            "database_bytes": db_bytes, "completed_this_batch": completed,
            "skipped": skipped, "attempted": attempted, "failed": failed,
            "remaining_periods": remaining,
            "elapsed_seconds": round(float(now_fn()) - started, 3)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="existing private history SQLite; never a Render DB")
    parser.add_argument("--start-period", default="2013-01")
    parser.add_argument("--end-period", required=True,
                        help="last period explicitly confirmed available in the source")
    parser.add_argument("--retrieved-on", required=True, help="Taiwan local retrieval date YYYY-MM-DD")
    parser.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS)
    parser.add_argument("--archive-automation-approved", action="store_true",
                        help="explicit operator attestation for automation on the MOPS archive route")
    args = parser.parse_args(argv)
    try:
        result = run_batch(
            args.db, args.start_period, args.end_period, retrieved_on=args.retrieved_on,
            max_requests=args.max_requests,
            permission_confirmed=args.archive_automation_approved,
        )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result["status"] in {"PASS", "BATCH_PASS"} else 2
    except MopsRevenueError as exc:
        print(json.dumps({"status": "STOPPED", "reason": exc.args[0]}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
