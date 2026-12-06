"""Rate-limited, resumable full-history FinMind monthly-revenue backfill.

Writes only to the SQLite path supplied by the caller. Progress is committed
per stock, so interruption preserves completed stocks and resume skips them.
No SnowyOwl or production-system dependency is used.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

from research.month_revenue_pilot_v1 import (
    EARLIEST, RevenuePilotError, _create_schema, _get_rows, _upsert,
    load_symbol_roster, parse_provider_rows,
)

SCHEMA_VERSION = "month-revenue-backfill-v1"
DEFAULT_REQUESTS_PER_HOUR = 250  # leaves 50 requests/hour under the 300/h unauthenticated cap


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _roster_digest(symbols: list[str]) -> str:
    return hashlib.sha256(("\n".join(symbols) + "\n").encode("ascii")).hexdigest()


def _init(conn: sqlite3.Connection, symbols: list[str], start_date: str) -> None:
    _create_schema(conn)
    conn.executescript("""
      CREATE TABLE IF NOT EXISTS month_revenue_backfill_meta (
        key TEXT PRIMARY KEY, value TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS month_revenue_backfill_progress (
        stock_id TEXT PRIMARY KEY,
        status TEXT NOT NULL CHECK(status IN ('DONE','ERROR')),
        row_count INTEGER NOT NULL,
        attempts INTEGER NOT NULL,
        last_error_code TEXT NULL,
        updated_at_utc TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS month_revenue_backfill_requests (
        request_id INTEGER PRIMARY KEY AUTOINCREMENT,
        stock_id TEXT NOT NULL,
        requested_at_utc TEXT NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_month_revenue_requests_time
        ON month_revenue_backfill_requests(requested_at_utc);
    """)
    expected = {
        "schema_version": SCHEMA_VERSION,
        "roster_sha256": _roster_digest(symbols),
        "start_date": start_date,
    }
    existing = dict(conn.execute("SELECT key,value FROM month_revenue_backfill_meta"))
    for key, value in expected.items():
        if key in existing and existing[key] != value:
            raise RevenuePilotError("backfill_database_identity_mismatch")
    conn.executemany("INSERT OR IGNORE INTO month_revenue_backfill_meta(key,value) VALUES(?,?)",
                     expected.items())
    conn.commit()


def _utc_seconds(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def _reserve_request(conn: sqlite3.Connection, stock_id: str, limit_per_hour: int,
                     *, now_fn=time.time, sleep_fn=time.sleep) -> None:
    """Persist the attempt before network I/O and enforce a rolling-hour cap."""
    while True:
        now = now_fn()
        cutoff = now - 3600
        cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat(timespec="seconds")
        stale = conn.execute(
            "SELECT COUNT(*) FROM month_revenue_backfill_requests WHERE requested_at_utc<=?",
            (cutoff_iso,)
        ).fetchone()[0]
        if stale:
            conn.execute("DELETE FROM month_revenue_backfill_requests WHERE requested_at_utc<=?",
                         (cutoff_iso,))
            conn.commit()
        count, oldest_raw, newest_raw = conn.execute(
            "SELECT COUNT(*),MIN(requested_at_utc),MAX(requested_at_utc) "
            "FROM month_revenue_backfill_requests WHERE requested_at_utc>?", (cutoff_iso,)
        ).fetchone()
        oldest = _utc_seconds(oldest_raw) if oldest_raw else None
        newest = _utc_seconds(newest_raw) if newest_raw else None
        interval_wait = (max(0.0, newest + 3600.0 / limit_per_hour - now)
                         if newest is not None else 0.0)
        if count < limit_per_hour and interval_wait <= 0:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO month_revenue_backfill_requests(stock_id,requested_at_utc) VALUES(?,?)",
                         (stock_id, datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")))
            conn.commit()
            return
        quota_wait = (max(0.0, oldest + 3600 - now + 0.05)
                      if count >= limit_per_hour and oldest is not None else 0.0)
        sleep_for = max(0.1, interval_wait, quota_wait)
        sleep_fn(sleep_for)


def run_backfill(symbols: list[str], db_path: str | Path, *, start_date: str = EARLIEST,
                 requests_per_hour: int = DEFAULT_REQUESTS_PER_HOUR,
                 max_requests: int | None = None, max_attempts: int = 3,
                 retry_failed: bool = False,
                 token: str = "", timeout: float = 20, request_fn=_get_rows,
                 now_fn=time.time, sleep_fn=time.sleep) -> dict:
    roster = sorted(str(s).strip() for s in symbols)
    if not roster or len(roster) != len(set(roster)) or any(not s.isdigit() for s in roster):
        raise RevenuePilotError("invalid_f10_symbol_roster")
    if not 1 <= requests_per_hour <= DEFAULT_REQUESTS_PER_HOUR:
        raise RevenuePilotError("requests_per_hour_out_of_safe_range")
    if max_requests is not None and max_requests < 1:
        raise RevenuePilotError("invalid_max_requests")
    if max_attempts < 1:
        raise RevenuePilotError("invalid_max_attempts")

    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    calls = 0
    db_text = str(db_path)
    conn = sqlite3.connect(db_text, timeout=20, uri=db_text.startswith("file:"))
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        _init(conn, roster, start_date)
        if retry_failed:
            conn.execute("UPDATE month_revenue_backfill_progress SET attempts=0 WHERE status='ERROR'")
            conn.commit()
        done = {r[0] for r in conn.execute(
            "SELECT stock_id FROM month_revenue_backfill_progress WHERE status='DONE'")}
        attempts_by_symbol = dict(conn.execute(
            "SELECT stock_id,attempts FROM month_revenue_backfill_progress"))
        for sid in roster:
            if sid in done:
                continue
            attempts = int(attempts_by_symbol.get(sid, 0))
            if attempts >= max_attempts:
                continue
            if max_requests is not None and calls >= max_requests:
                break
            _reserve_request(conn, sid, requests_per_hour, now_fn=now_fn, sleep_fn=sleep_fn)
            calls += 1
            attempts += 1
            try:
                raw = request_fn(sid, start_date, token=token, timeout=timeout)
                rows, _span = parse_provider_rows(sid, raw)
                if not rows:
                    raise RevenuePilotError("empty_history_for_symbol")
                conn.execute("BEGIN IMMEDIATE")
                _upsert(conn, rows)
                conn.execute("""INSERT INTO month_revenue_backfill_progress
                    (stock_id,status,row_count,attempts,last_error_code,updated_at_utc)
                    VALUES(?,?,?,?,NULL,?) ON CONFLICT(stock_id) DO UPDATE SET
                    status='DONE',row_count=excluded.row_count,attempts=excluded.attempts,
                    last_error_code=NULL,updated_at_utc=excluded.updated_at_utc""",
                    (sid, "DONE", len(rows), attempts, _now_utc()))
                conn.commit()
            except RevenuePilotError as exc:
                conn.rollback()
                if exc.code in {"provider_http_401", "provider_http_403", "provider_http_429"}:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("""INSERT INTO month_revenue_backfill_progress
                        (stock_id,status,row_count,attempts,last_error_code,updated_at_utc)
                        VALUES(?,?,?,?,?,?) ON CONFLICT(stock_id) DO UPDATE SET
                        status='ERROR',attempts=excluded.attempts,last_error_code=excluded.last_error_code,
                        updated_at_utc=excluded.updated_at_utc""",
                        (sid, "ERROR", 0, attempts, exc.code, _now_utc()))
                    conn.commit()
                    break
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""INSERT INTO month_revenue_backfill_progress
                    (stock_id,status,row_count,attempts,last_error_code,updated_at_utc)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(stock_id) DO UPDATE SET
                    status='ERROR',attempts=excluded.attempts,last_error_code=excluded.last_error_code,
                    updated_at_utc=excluded.updated_at_utc""",
                    (sid, "ERROR", 0, attempts, exc.code, _now_utc()))
                conn.commit()
            except Exception:
                # Persist a bounded, non-sensitive error code; never print an
                # arbitrary provider/library exception or its request details.
                conn.rollback()
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""INSERT INTO month_revenue_backfill_progress
                    (stock_id,status,row_count,attempts,last_error_code,updated_at_utc)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(stock_id) DO UPDATE SET
                    status='ERROR',attempts=excluded.attempts,last_error_code=excluded.last_error_code,
                    updated_at_utc=excluded.updated_at_utc""",
                    (sid, "ERROR", 0, attempts, "unexpected_provider_error", _now_utc()))
                conn.commit()
            # Do not emit provider exception text, raw rows, or credentials.
        done_count = conn.execute(
            "SELECT COUNT(*) FROM month_revenue_backfill_progress WHERE status='DONE'").fetchone()[0]
        error_count = conn.execute(
            "SELECT COUNT(*) FROM month_revenue_backfill_progress WHERE status='ERROR'").fetchone()[0]
        rows_count = conn.execute("SELECT COUNT(*) FROM stock_month_revenue").fetchone()[0]
        complete = done_count == len(roster)
        if complete:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR REPLACE INTO month_revenue_backfill_meta(key,value) VALUES('completed_at_utc',?)",
                         (_now_utc(),))
            conn.commit()
    finally:
        conn.close()
    return {
        "status": "COMPLETE" if complete else "PARTIAL",
        "roster_symbols": len(roster), "completed_symbols": done_count,
        "error_symbols": error_count, "requests_this_run": calls,
        "period_rows_stored": rows_count, "elapsed_seconds": round(time.monotonic() - started, 3),
        "database_bytes": path.stat().st_size if path.exists() else 0,
        "roster_sha256": _roster_digest(roster),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols-file", required=True)
    parser.add_argument("--db", required=True, help="Isolated staging SQLite path")
    parser.add_argument("--start-date", default=EARLIEST)
    parser.add_argument("--requests-per-hour", type=int, default=DEFAULT_REQUESTS_PER_HOUR)
    parser.add_argument("--max-requests", type=int, default=None,
                        help="Optional batch cap; omit to continue until complete or interrupted")
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--retry-failed", action="store_true",
                        help="Reset bounded attempts for prior ERROR symbols and retry them")
    parser.add_argument("--timeout", type=float, default=20)
    args = parser.parse_args(argv)
    try:
        symbols = load_symbol_roster(args.symbols_file)
        token = os.environ.get("FINMIND_TOKEN", "").strip()
        result = run_backfill(
            symbols, args.db, start_date=args.start_date,
            requests_per_hour=args.requests_per_hour, max_requests=args.max_requests,
            max_attempts=args.max_attempts, retry_failed=args.retry_failed,
            token=token, timeout=args.timeout)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result["status"] == "COMPLETE" else 3
    except RevenuePilotError as exc:
        print(json.dumps({"status": "STOPPED", "reason": exc.code}, ensure_ascii=False))
        return 2
    except OSError:
        print(json.dumps({"status": "STOPPED", "reason": "local_io_error"}, ensure_ascii=False))
        return 2
    except Exception:
        print(json.dumps({"status": "STOPPED", "reason": "unexpected_local_error"}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
