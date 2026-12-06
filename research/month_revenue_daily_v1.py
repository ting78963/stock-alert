"""Isolated FinMind monthly-revenue incremental and snapshot-sync primitives.

All network access is injected or called by an explicit Actions producer. The
Render-side API only validates and atomically merges a private SQLite snapshot
into an existing application database; it is never a scanner prerequisite.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import shutil
import tempfile
import time
from contextlib import closing
from typing import Callable, Mapping, Sequence
from zipfile import ZIP_DEFLATED, ZipFile

from research.month_revenue_pilot_v1 import (
    EARLIEST, RevenuePilotError, _create_schema, _upsert, parse_provider_rows,
)

SCHEMA = "stock_month_revenue_snapshot_v1"
TABLE = "stock_month_revenue"
META_TABLE = "month_revenue_sync_meta"
MAX_REQUESTS_PER_HOUR = 250
MAX_REQUESTS_PER_RUN = 250
MAX_REVENUE_DB_BYTES = 256 * 1024 * 1024
MIN_DISK_RESERVE_BYTES = 150 * 1024 * 1024
ARCHIVE_DB_MEMBER = "month_revenue.sqlite3"
ARCHIVE_MANIFEST_MEMBER = "manifest.json"


class MonthRevenueError(ValueError):
    """Sanitized data, transport or persistence failure."""


def month_index(period: str) -> int:
    try:
        year, month = (int(x) for x in str(period).split("-", 1))
    except (TypeError, ValueError):
        raise MonthRevenueError("invalid_revenue_period") from None
    if year < 1900 or not 1 <= month <= 12:
        raise MonthRevenueError("invalid_revenue_period")
    return year * 12 + month - 1


def period_text(index: int) -> str:
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def target_period_for_day(day: date | str) -> str:
    """The most recently completed revenue month, not the current calendar month."""
    value = date.fromisoformat(day) if isinstance(day, str) else day
    idx = value.year * 12 + value.month - 2
    return period_text(idx)


def provider_start_for_period(period: str) -> str:
    idx = month_index(period) + 1
    year, month = idx // 12, idx % 12 + 1
    return f"{year:04d}-{month:02d}-01"


def _validate_snapshot_period(target_period: str, as_of_date: str) -> None:
    idx = month_index(target_period)
    as_of = date.fromisoformat(as_of_date)
    next_period_start = date.fromisoformat(provider_start_for_period(target_period))
    if idx > month_index(as_of.strftime("%Y-%m")) or next_period_start > as_of:
        raise MonthRevenueError("snapshot_target_period_in_future")


def validate_symbols(symbols: Sequence[str]) -> list[str]:
    values = [str(x).strip() for x in symbols]
    if not values or any(not x.isdigit() for x in values) or len(values) != len(set(values)):
        raise MonthRevenueError("invalid_f10_roster")
    return sorted(values)


def roster_sha256(symbols: Sequence[str]) -> str:
    return hashlib.sha256(("\n".join(validate_symbols(symbols)) + "\n").encode("ascii")).hexdigest()


def latest_period_by_symbol(conn: sqlite3.Connection, symbols: Sequence[str]) -> dict[str, str]:
    _create_schema(conn)
    result = {}
    for sid in symbols:
        row = conn.execute(
            f"SELECT revenue_year,revenue_month FROM {TABLE} WHERE stock_id=? "
            "ORDER BY revenue_year DESC,revenue_month DESC LIMIT 1", (sid,)
        ).fetchone()
        if row:
            result[sid] = f"{int(row[0]):04d}-{int(row[1]):02d}"
    return result


def pending_symbols(symbols: Sequence[str], target_period: str,
                    latest: Mapping[str, str | None]) -> list[str]:
    threshold = month_index(target_period)
    return [sid for sid in validate_symbols(symbols)
            if latest.get(sid) is None or month_index(latest[sid]) < threshold]


def correction_due(last_check: date | str | None, today: date | str,
                   interval_days: int = 90) -> bool:
    if interval_days < 1:
        raise MonthRevenueError("invalid_correction_interval")
    current = date.fromisoformat(today) if isinstance(today, str) else today
    if last_check is None:
        return True
    previous = date.fromisoformat(last_check) if isinstance(last_check, str) else last_check
    return (current - previous).days >= interval_days


def acquisition_day_number(first_observed_date: str | None,
                           as_of_date: date | str) -> int | None:
    """Return natural-calendar Day N from first successful retrieval (Day 1)."""
    if not first_observed_date:
        return None
    try:
        first = date.fromisoformat(str(first_observed_date))
        current = date.fromisoformat(as_of_date) if isinstance(as_of_date, str) else as_of_date
    except (TypeError, ValueError):
        return None
    delta = (current - first).days
    return delta + 1 if delta >= 0 else None


def _recompute_symbol(conn: sqlite3.Connection, sid: str) -> None:
    rows = conn.execute(
        f"SELECT provider_date,revenue_year,revenue_month,revenue,create_time FROM {TABLE} "
        "WHERE stock_id=? ORDER BY revenue_year,revenue_month", (sid,)
    ).fetchall()
    source = [{"date": r[0], "stock_id": sid, "revenue_year": r[1],
               "revenue_month": r[2], "revenue": r[3], "create_time": r[4] or ""}
              for r in rows]
    normalized, _ = parse_provider_rows(sid, source)
    conn.executemany(
        f"UPDATE {TABLE} SET yoy_pct=?,mom_pct=?,months_high=?,create_time=? "
        "WHERE stock_id=? AND revenue_year=? AND revenue_month=?",
        [(r["yoy_pct"], r["mom_pct"], r["months_high"], r["create_time"] or None,
          sid, r["revenue_year"], r["revenue_month"]) for r in normalized],
    )


def _ensure_rate_log(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS month_revenue_request_log(
        request_id INTEGER PRIMARY KEY AUTOINCREMENT,
        requested_at_utc TEXT NOT NULL,
        stock_id TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_month_revenue_request_time "
                 "ON month_revenue_request_log(requested_at_utc)")


def _correction_todo(conn: sqlite3.Connection, symbols: Sequence[str], today: str,
                     interval_days: int = 90) -> list[str]:
    conn.execute("CREATE TABLE IF NOT EXISTS month_revenue_correction_check("
                 "stock_id TEXT PRIMARY KEY,last_checked TEXT NOT NULL)")
    threshold = date.fromisoformat(today) - timedelta(days=interval_days)
    checked = dict(conn.execute("SELECT stock_id,last_checked FROM month_revenue_correction_check"))
    return [sid for sid in symbols if sid not in checked or
            date.fromisoformat(checked[sid]) <= threshold]


def _pending_check_todo(conn: sqlite3.Connection, symbols: Sequence[str],
                        target_period: str) -> list[str]:
    conn.execute("CREATE TABLE IF NOT EXISTS month_revenue_pending_check("
                 "target_period TEXT NOT NULL,stock_id TEXT NOT NULL,last_attempt_utc TEXT NOT NULL,"
                 "PRIMARY KEY(target_period,stock_id))")
    last = dict(conn.execute(
        "SELECT stock_id,last_attempt_utc FROM month_revenue_pending_check WHERE target_period=?",
        (target_period,)))
    return sorted(symbols, key=lambda sid: (last.get(sid, ""), sid))


def _mark_pending_attempt(conn: sqlite3.Connection, sid: str, target_period: str,
                          at_epoch: float) -> None:
    at = datetime.fromtimestamp(at_epoch, timezone.utc).isoformat(timespec="microseconds")
    conn.execute("INSERT INTO month_revenue_pending_check(target_period,stock_id,last_attempt_utc) "
                 "VALUES(?,?,?) ON CONFLICT(target_period,stock_id) DO UPDATE SET "
                 "last_attempt_utc=excluded.last_attempt_utc", (target_period, sid, at))
    conn.commit()


def _reserve_request(conn: sqlite3.Connection, sid: str, *, now_fn=time.time,
                     sleep_fn=time.sleep, rate: int = MAX_REQUESTS_PER_HOUR) -> None:
    if not 1 <= rate <= MAX_REQUESTS_PER_HOUR:
        raise MonthRevenueError("request_rate_out_of_range")
    _ensure_rate_log(conn)
    while True:
        now = now_fn()
        cutoff = now - 3600
        cutoff_text = datetime.fromtimestamp(cutoff, timezone.utc).isoformat(timespec="microseconds")
        stale = conn.execute("SELECT COUNT(*) FROM month_revenue_request_log WHERE requested_at_utc<=?",
                             (cutoff_text,)).fetchone()[0]
        if stale:
            conn.execute("DELETE FROM month_revenue_request_log WHERE requested_at_utc<=?", (cutoff_text,))
            conn.commit()
        count, oldest_text, newest_text = conn.execute(
            "SELECT COUNT(*),MIN(requested_at_utc),MAX(requested_at_utc) FROM month_revenue_request_log "
            "WHERE requested_at_utc>?", (cutoff_text,)
        ).fetchone()
        oldest = datetime.fromisoformat(oldest_text).timestamp() if oldest_text else None
        newest = datetime.fromisoformat(newest_text).timestamp() if newest_text else None
        spacing = max(0.0, newest + 3600.0 / rate - now) if newest is not None else 0.0
        quota_wait = max(0.0, oldest + 3600 - now + 0.05) if count >= rate and oldest is not None else 0.0
        if count < rate and spacing <= 0:
            conn.execute("BEGIN IMMEDIATE")
            at = datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="microseconds")
            conn.execute("INSERT INTO month_revenue_request_log(requested_at_utc,stock_id) VALUES(?,?)",
                         (at, sid))
            conn.commit()
            return
        sleep_fn(max(0.1, spacing, quota_wait))


def run_incremental(db_path: str | Path, symbols: Sequence[str], target_period: str,
                    request_fn: Callable, *, max_requests: int = MAX_REQUESTS_PER_RUN,
                    attempts: int = 3, token: str = "", timeout: float = 20,
                    now_fn=time.time, sleep_fn=time.sleep,
                    mode: str = "pending", correction_months: int = 12,
                    as_of_date: date | str | None = None) -> dict:
    """Fetch only due symbols (or correction window) and checkpoint per symbol.

    This function is intended for the Actions runner and an Actions-side copy
    of the existing history SQLite. The caller exports that SQLite snapshot as
    a private artifact; Render never calls this function or FinMind.
    """
    ids = validate_symbols(symbols)
    month_index(target_period)
    if mode not in {"pending", "correction"}:
        raise MonthRevenueError("invalid_update_mode")
    if not 1 <= max_requests <= MAX_REQUESTS_PER_RUN or not 1 <= attempts <= 3:
        raise MonthRevenueError("incremental_limits_invalid")
    if correction_months < 1 or correction_months > 24:
        raise MonthRevenueError("correction_window_invalid")
    path = Path(db_path)
    if not path.is_file():
        raise MonthRevenueError("staging_database_missing")
    conn = sqlite3.connect(str(path), timeout=20)
    updated_symbols: set[str] = set()
    failed_symbols: set[str] = set()
    calls = 0
    errors: dict[str, int] = {}
    try:
        _create_schema(conn)
        today = (date.fromisoformat(as_of_date) if isinstance(as_of_date, str) else
                 as_of_date if isinstance(as_of_date, date) else date.today()).isoformat()
        latest = latest_period_by_symbol(conn, ids)
        if mode == "pending":
            pending_now = pending_symbols(ids, target_period, latest)
            todo = _pending_check_todo(conn, pending_now, target_period)[:max_requests]
            start_date = None  # derive per symbol so earlier publication gaps can catch up
        else:
            todo = _correction_todo(conn, ids, today)
            start_idx = max(month_index(EARLIEST[:7]), month_index(target_period) - correction_months + 1)
            # Provider date labels the following calendar month; this returns
            # the first date corresponding to the first requested revenue month.
            start_date = provider_start_for_period(period_text(start_idx - 1))
        for sid in todo:
            if calls >= max_requests:
                break
            if mode == "pending":
                prior_period = latest.get(sid)
                start_date = (provider_start_for_period(period_text(month_index(prior_period) + 1))
                              if prior_period else EARLIEST)
            got_rows = None
            for attempt in range(attempts):
                _reserve_request(conn, sid, now_fn=now_fn, sleep_fn=sleep_fn)
                calls += 1
                if mode == "pending":
                    _mark_pending_attempt(conn, sid, target_period, now_fn())
                try:
                    raw = request_fn(sid, start_date, token=token, timeout=timeout)
                    normalized, _span = parse_provider_rows(sid, raw)
                    if mode == "pending":
                        start_idx = month_index(start_date[:7]) - 1
                        target_idx = month_index(target_period)
                        normalized = [r for r in normalized if start_idx <= r["period_index"] <= target_idx]
                    else:
                        low = month_index(start_date[:7]) - 1
                        high = month_index(target_period)
                        normalized = [r for r in normalized
                                      if low <= r["period_index"] <= high]
                    got_rows = normalized
                    break
                except RevenuePilotError as exc:
                    code = exc.code
                    if code in {"provider_http_401", "provider_http_403", "provider_http_429"}:
                        errors[code] = errors.get(code, 0) + 1
                        failed_symbols.add(sid)
                        got_rows = None
                        break
                    errors[code] = errors.get(code, 0) + 1
                except Exception:
                    errors["provider_unexpected_error"] = errors.get("provider_unexpected_error", 0) + 1
                if calls >= max_requests:
                    break
            if got_rows is None:
                failed_symbols.add(sid)
                if any(code in errors for code in ("provider_http_401", "provider_http_403", "provider_http_429")):
                    break
                continue
            if got_rows is not None:
                # Only the current target month receives a first-observed date.
                # Older rows fetched to fill gaps or corrections remain NULL,
                # so historical backfill cannot masquerade as Day 1.
                target_idx = month_index(target_period)
                for revenue_row in got_rows:
                    revenue_row["first_observed_date"] = (
                        today if mode == "pending" and revenue_row["period_index"] == target_idx
                        else None)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if got_rows:
                        _upsert(conn, got_rows)
                        _recompute_symbol(conn, sid)
                    if mode == "correction":
                        conn.execute("INSERT INTO month_revenue_correction_check(stock_id,last_checked) "
                                     "VALUES(?,?) ON CONFLICT(stock_id) DO UPDATE SET "
                                     "last_checked=excluded.last_checked", (sid, today))
                    conn.commit()
                    if any(r["revenue_year"] * 12 + r["revenue_month"] - 1 == month_index(target_period)
                           for r in got_rows):
                        updated_symbols.add(sid)
                except Exception:
                    conn.rollback()
                    failed_symbols.add(sid)
                    errors["sqlite_symbol_transaction_failed"] = errors.get("sqlite_symbol_transaction_failed", 0) + 1
            # No row for the target period is a normal pending state; no zero is fabricated.
    finally:
        conn.close()

    latest2 = {}
    with sqlite3.connect(str(path), timeout=10) as conn:
        latest2 = latest_period_by_symbol(conn, ids)
    remaining = set(pending_symbols(ids, target_period, latest2))
    # API/SQLite failures stay separately visible while remaining pending.
    still_pending = remaining - failed_symbols if mode == "pending" else set()
    still_pending |= (set(todo) - updated_symbols - failed_symbols
                     if mode == "pending" and calls >= max_requests else set())
    if mode == "correction":
        with sqlite3.connect(str(path), timeout=10) as conn:
            correction_remaining = _correction_todo(conn, ids, today)
        work_remaining = bool(correction_remaining)
    else:
        correction_remaining = []
        work_remaining = bool(remaining)
    return {
        "status": "COMPLETE" if not work_remaining and not failed_symbols else "PARTIAL",
        "source": "FinMind", "target_period": target_period, "mode": mode,
        "f10_symbol_count": len(ids), "f10_symbols_sha256": roster_sha256(ids),
        "updated_symbols": sorted(updated_symbols), "pending_symbols": sorted(still_pending),
        "correction_pending_symbols": correction_remaining,
        "failed_symbols": sorted(failed_symbols), "requests": calls,
        "error_counts": errors,
    }


def _db_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def create_snapshot_archive(db_path: str | Path, output: str | Path,
                            symbols: Sequence[str], *, target_period: str,
                            as_of_date: str, data_class: str = "PROVIDER_SNAPSHOT",
                            update_summary: Mapping | None = None,
                            updated_count: int | None = None) -> dict:
    """Create a repeatable private Artifact ZIP from a consistent SQLite backup."""
    ids = validate_symbols(symbols)
    _validate_snapshot_period(target_period, as_of_date)
    if data_class not in {"PROVIDER_SNAPSHOT", "SYNTHETIC_ONLY"}:
        raise MonthRevenueError("snapshot_data_class_invalid")
    if data_class == "PROVIDER_SNAPSHOT" and (update_summary or {}).get("source") not in {
            "FinMind", "MOPS_T21_OPEN_DATA"}:
        raise MonthRevenueError("provider_source_required")
    target = Path(db_path)
    if not target.is_file():
        raise MonthRevenueError("staging_database_missing")
    out = Path(output)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="month-revenue-snapshot-") as td:
        snapshot = Path(td) / ARCHIVE_DB_MEMBER
        with closing(sqlite3.connect(str(target), timeout=20)) as src:
            with closing(sqlite3.connect(str(snapshot))) as dst:
                src.backup(dst)
        if snapshot.stat().st_size > MAX_REVENUE_DB_BYTES:
            raise MonthRevenueError("snapshot_database_too_large")
        observation = _manifest_observation((update_summary or {}).get("observation"))
        manifest = {
            "schema": SCHEMA, "source": (update_summary or {}).get("source", "SYNTHETIC"),
            "data_class": data_class, "as_of_date": date.fromisoformat(as_of_date).isoformat(),
            "target_period": target_period, "f10_symbol_count": len(ids),
            "f10_symbols_sha256": roster_sha256(ids),
            "updated_count": (int(updated_count) if updated_count is not None else
                              len((update_summary or {}).get("updated_symbols", []))),
            "pending_count": len((update_summary or {}).get("pending_symbols", [])),
            "failed_count": int((update_summary or {}).get(
                "failed_count", len((update_summary or {}).get("failed_symbols", [])))),
            "observation": observation,
            "database_sha256": _db_hash(snapshot),
        }
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")
        tmp_out = out.with_suffix(out.suffix + ".pending")
        try:
            with ZipFile(tmp_out, "w", ZIP_DEFLATED) as archive:
                archive.write(snapshot, ARCHIVE_DB_MEMBER)
                archive.writestr(ARCHIVE_MANIFEST_MEMBER, manifest_bytes)
            os.replace(tmp_out, out)
        except Exception:
            tmp_out.unlink(missing_ok=True)
            raise
    return manifest


def _manifest_observation(value: object) -> dict | None:
    """Keep only compact daily counts and source hashes in private metadata."""
    if not isinstance(value, Mapping):
        return None
    markets = {}
    source_markets = value.get("markets")
    if isinstance(source_markets, Mapping):
        for market, row in source_markets.items():
            if market not in {"sii", "otc"} or not isinstance(row, Mapping):
                continue
            markets[market] = {key: row.get(key) for key in (
                "status", "period", "prior_period", "valid_count", "prior_valid_count",
                "new_filing_count", "current_correction_count", "prior_correction_count",
                "provider_report_date", "source_sha256", "reason") if key in row}
    coverage = value.get("f10_coverage")
    safe_coverage = None
    if isinstance(coverage, Mapping):
        safe_coverage = {key: coverage.get(key) for key in (
            "sii_unique", "otc_unique", "market_unique", "f10_total", "f10_covered",
            "f10_coverage_pct") if key in coverage}
        if "cross_market_overlap" in coverage:
            safe_coverage["cross_market_overlap_count"] = len(coverage.get("cross_market_overlap") or [])
        if "f10_missing" in coverage:
            safe_coverage["f10_missing_count"] = len(coverage.get("f10_missing") or [])
    return {"source": value.get("source"), "retrieved_on": value.get("retrieved_on"),
            "markets": markets, "f10_coverage": safe_coverage}


def _table_columns(conn: sqlite3.Connection, schema: str, table: str) -> tuple[str, ...]:
    return tuple(row[1] for row in conn.execute(f"PRAGMA {schema}.table_info({table})"))


def _optional_nonnegative_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise MonthRevenueError("mops_observation_count_invalid")
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        raise MonthRevenueError("mops_observation_count_invalid") from None
    if result < 0 or str(result) != str(value):
        raise MonthRevenueError("mops_observation_count_invalid")
    return result


def merge_snapshot_db(target_db: str | Path, snapshot_db: str | Path,
                      manifest: Mapping, expected_symbols: Sequence[str],
                      expected_as_of_date: str) -> dict:
    """Atomically merge current F10 history; stale artifacts never overwrite newer data."""
    ids = validate_symbols(expected_symbols)
    day = date.fromisoformat(expected_as_of_date).isoformat()
    if manifest.get("schema") != SCHEMA or manifest.get("as_of_date") != day:
        raise MonthRevenueError("snapshot_identity_or_date_mismatch")
    _validate_snapshot_period(str(manifest.get("target_period", "")), day)
    if int(manifest.get("f10_symbol_count", -1)) != len(ids):
        raise MonthRevenueError("snapshot_f10_count_mismatch")
    if manifest.get("f10_symbols_sha256") != roster_sha256(ids):
        raise MonthRevenueError("snapshot_f10_roster_mismatch")
    if (manifest.get("data_class") == "PROVIDER_SNAPSHOT"
            and manifest.get("source") not in {"FinMind", "MOPS_T21_OPEN_DATA"}):
        raise MonthRevenueError("snapshot_source_mismatch")
    if manifest.get("data_class") not in {"PROVIDER_SNAPSHOT", "SYNTHETIC_ONLY"}:
        raise MonthRevenueError("snapshot_data_class_invalid")
    source = Path(snapshot_db)
    target = Path(target_db)
    if not target.is_file() or not source.is_file():
        raise MonthRevenueError("database_path_missing")
    if source.stat().st_size > MAX_REVENUE_DB_BYTES:
        raise MonthRevenueError("snapshot_database_too_large")
    # Keep the established 150 MiB persistent-disk reserve. The snapshot is
    # staged separately, while SQLite may need a rollback journal comparable
    # to the existing target size during the atomic merge.
    try:
        free_bytes = shutil.disk_usage(target.parent).free
    except OSError:
        raise MonthRevenueError("disk_space_unavailable") from None
    required = MIN_DISK_RESERVE_BYTES + source.stat().st_size + target.stat().st_size
    if free_bytes < required:
        raise MonthRevenueError("disk_reserve_would_be_breached")
    conn = sqlite3.connect(str(target), timeout=10, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("ATTACH DATABASE ? AS revenue_snapshot", (str(source.resolve()),))
        source_columns = _table_columns(conn, "revenue_snapshot", TABLE)
        legacy_columns = ("stock_id", "revenue_year", "revenue_month", "provider_date", "revenue",
                          "yoy_pct", "mom_pct", "months_high", "create_time")
        if source_columns == legacy_columns:
            # Older research artifacts are upgraded additively; prior rows
            # have no trustworthy acquisition date and therefore become NULL.
            conn.execute(f"ALTER TABLE revenue_snapshot.{TABLE} "
                         "ADD COLUMN first_observed_date TEXT NULL")
            conn.execute(f"ALTER TABLE revenue_snapshot.{TABLE} "
                         "ADD COLUMN source TEXT NOT NULL DEFAULT 'LEGACY_UNVERIFIED'")
        elif source_columns == legacy_columns + ("first_observed_date",):
            conn.execute(f"ALTER TABLE revenue_snapshot.{TABLE} "
                         "ADD COLUMN source TEXT NOT NULL DEFAULT 'LEGACY_UNVERIFIED'")
        elif source_columns not in (legacy_columns + ("first_observed_date", "source"),
                                    legacy_columns + ("source", "first_observed_date")):
            raise MonthRevenueError("snapshot_table_schema_mismatch")
        source_count, distinct_count, min_day, max_day = conn.execute(
            f"SELECT COUNT(*),COUNT(DISTINCT stock_id),MIN(provider_date),MAX(provider_date) "
            f"FROM revenue_snapshot.{TABLE}"
        ).fetchone()
        if not source_count or distinct_count > len(ids):
            raise MonthRevenueError("snapshot_row_counts_invalid")
        future_rows = conn.execute(
            f"SELECT 1 FROM revenue_snapshot.{TABLE} WHERE "
            "(revenue_year*12+revenue_month-1)>? LIMIT 1",
            (month_index(str(manifest["target_period"])),),
        ).fetchone()
        if future_rows:
            raise MonthRevenueError("snapshot_contains_future_revenue_period")
        allowed = set(ids)
        extra = [r[0] for r in conn.execute(
            f"SELECT DISTINCT stock_id FROM revenue_snapshot.{TABLE}") if r[0] not in allowed]
        if extra:
            raise MonthRevenueError("snapshot_contains_non_f10_symbol")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"CREATE TABLE IF NOT EXISTS main.{TABLE} ("
                     "stock_id TEXT NOT NULL,revenue_year INTEGER NOT NULL,revenue_month INTEGER NOT NULL "
                     "CHECK(revenue_month BETWEEN 1 AND 12),provider_date TEXT NOT NULL,revenue REAL NOT NULL,"
                     "yoy_pct REAL NULL,mom_pct REAL NULL,months_high INTEGER NULL,create_time TEXT NULL,"
                     "first_observed_date TEXT NULL,source TEXT NOT NULL DEFAULT 'LEGACY_UNVERIFIED',"
                     "PRIMARY KEY(stock_id,revenue_year,revenue_month))")
        target_columns = _table_columns(conn, "main", TABLE)
        if target_columns == legacy_columns:
            conn.execute(f"ALTER TABLE main.{TABLE} ADD COLUMN first_observed_date TEXT NULL")
            conn.execute(f"ALTER TABLE main.{TABLE} ADD COLUMN source TEXT NOT NULL DEFAULT 'LEGACY_UNVERIFIED'")
        elif target_columns == legacy_columns + ("first_observed_date",):
            conn.execute(f"ALTER TABLE main.{TABLE} ADD COLUMN source TEXT NOT NULL DEFAULT 'LEGACY_UNVERIFIED'")
        if _table_columns(conn, "main", TABLE) != _table_columns(conn, "revenue_snapshot", TABLE):
            raise MonthRevenueError("target_table_schema_mismatch")
        conn.execute(f"CREATE TABLE IF NOT EXISTS main.{META_TABLE} (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        existing_period = conn.execute(f"SELECT value FROM main.{META_TABLE} WHERE key='target_period'").fetchone()
        if existing_period and month_index(str(manifest["target_period"])) < month_index(existing_period[0]):
            raise MonthRevenueError("stale_revenue_snapshot")
        conn.execute(f"""INSERT INTO main.{TABLE}
          SELECT stock_id,revenue_year,revenue_month,provider_date,revenue,yoy_pct,mom_pct,months_high,create_time,first_observed_date,source
          FROM revenue_snapshot.{TABLE}
          WHERE 1
          ON CONFLICT(stock_id,revenue_year,revenue_month) DO UPDATE SET
           provider_date=excluded.provider_date,revenue=excluded.revenue,yoy_pct=excluded.yoy_pct,
           mom_pct=excluded.mom_pct,months_high=excluded.months_high,create_time=excluded.create_time,
           first_observed_date=COALESCE(main.{TABLE}.first_observed_date,excluded.first_observed_date),
           source=excluded.source
          WHERE excluded.provider_date>=main.{TABLE}.provider_date""")
        conn.execute(f"INSERT INTO main.{META_TABLE}(key,value) VALUES('target_period',?) "
                     f"ON CONFLICT(key) DO UPDATE SET value=excluded.value", (manifest["target_period"],))
        source_name = str(manifest.get("source") or "UNKNOWN")
        conn.execute(f"INSERT INTO main.{META_TABLE}(key,value) VALUES('source',?) "
                     f"ON CONFLICT(key) DO UPDATE SET value=excluded.value", (source_name,))
        observation = manifest.get("observation")
        observation_count = 0
        if source_name == "MOPS_T21_OPEN_DATA" and isinstance(observation, Mapping):
            observed_day = date.fromisoformat(str(observation.get("retrieved_on", day))).isoformat()
            markets = observation.get("markets")
            coverage = observation.get("f10_coverage")
            f10_total = coverage.get("f10_total") if isinstance(coverage, Mapping) else None
            conn.execute("""CREATE TABLE IF NOT EXISTS main.mops_daily_observation(
              retrieved_on TEXT NOT NULL, market TEXT NOT NULL CHECK(market IN ('sii','otc')),
              revenue_period TEXT NOT NULL, provider_report_date TEXT NULL,
              status TEXT NOT NULL, f10_count INTEGER NULL, valid_count INTEGER NULL,
              new_filing_count INTEGER NULL, current_correction_count INTEGER NULL,
              prior_correction_count INTEGER NULL, source_sha256 TEXT NULL,
              PRIMARY KEY(retrieved_on,market,revenue_period))""")
            observation_rows = []
            if isinstance(markets, Mapping):
                for market in ("sii", "otc"):
                    item = markets.get(market)
                    if not isinstance(item, Mapping):
                        continue
                    period = str(item.get("period") or "UNKNOWN")
                    if period != "UNKNOWN":
                        month_index(period)
                    digest = item.get("source_sha256")
                    if digest is not None and (not isinstance(digest, str) or len(digest) != 64
                                               or any(c not in "0123456789abcdef" for c in digest.lower())):
                        raise MonthRevenueError("mops_observation_hash_invalid")
                    report_date = item.get("provider_report_date")
                    observation_rows.append((observed_day, market, period,
                        str(report_date) if report_date is not None else None,
                        str(item.get("status") or "UNKNOWN"),
                        _optional_nonnegative_int(f10_total),
                        _optional_nonnegative_int(item.get("valid_count")),
                        _optional_nonnegative_int(item.get("new_filing_count")),
                        _optional_nonnegative_int(item.get("current_correction_count")),
                        _optional_nonnegative_int(item.get("prior_correction_count")), digest))
            conn.executemany("""INSERT INTO main.mops_daily_observation VALUES(?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(retrieved_on,market,revenue_period) DO UPDATE SET
              provider_report_date=excluded.provider_report_date,status=excluded.status,
              f10_count=excluded.f10_count,valid_count=excluded.valid_count,
              new_filing_count=excluded.new_filing_count,
              current_correction_count=excluded.current_correction_count,
              prior_correction_count=excluded.prior_correction_count,
              source_sha256=excluded.source_sha256""", observation_rows)
            observation_count = len(observation_rows)
        conn.commit()
        stored = conn.execute(f"SELECT COUNT(*) FROM main.{TABLE}").fetchone()[0]
        return {"status": "PASS", "source": source_name,
                "target_period": manifest["target_period"], "source_rows": source_count,
                "stored_rows": stored, "f10_symbols": len(ids),
                "pending_count": int(manifest.get("pending_count", 0)),
                "failed_count": int(manifest.get("failed_count", 0)),
                "observation_rows": observation_count,
                "snapshot_provider_date_range": [min_day, max_day]}
    except MonthRevenueError:
        if conn.in_transaction:
            conn.rollback()
        raise
    except sqlite3.Error:
        if conn.in_transaction:
            conn.rollback()
        raise MonthRevenueError("sqlite_snapshot_merge_failed") from None
    finally:
        try:
            conn.execute("DETACH DATABASE revenue_snapshot")
        except sqlite3.Error:
            pass
        conn.close()


def sync_summary(db_path: str | Path, symbols: Sequence[str], target_period: str) -> dict:
    ids = validate_symbols(symbols)
    with closing(sqlite3.connect(str(db_path), timeout=5)) as conn:
        _create_schema(conn)
        latest = latest_period_by_symbol(conn, ids)
        ready = [sid for sid in ids if latest.get(sid) and month_index(latest[sid]) >= month_index(target_period)]
        pending = [sid for sid in ids if sid not in set(ready)]
        rows = conn.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE stock_id IN ({','.join('?' for _ in ids)})",
                            ids).fetchone()[0]
    return {"symbols": len(ids), "updated": len(ready), "pending": len(pending),
            "rows": rows, "target_period": target_period}
