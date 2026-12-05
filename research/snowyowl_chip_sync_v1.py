"""Minimal, fail-closed SnowyOwl latest-snapshot -> existing SQLite adapter.

This module has no SnowyOwl, HTTP, Render, or third-party dependency. The
producer supplies one normalized latest-day payload; the caller supplies the
already-known trading date and recognized-symbol universe. Production use is
not enabled by this research module.
"""
from __future__ import annotations

from datetime import date, datetime
import json
import math
import sqlite3
from pathlib import Path
from typing import Mapping, Sequence


SCHEMA = "snowyowl_chip_snapshot_v1"
TABLE = "chip_concentration_latest"
FIELDS = ("concentration_1d", "concentration_3d", "concentration_5d")
COLUMNS = ("stock_id", "trade_date", *FIELDS)


class ChipSyncError(ValueError):
    """Safe validation or persistence failure; messages contain no payload."""


def _iso_day(value: object) -> str:
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    try:
        parsed = date.fromisoformat(text)
    except (TypeError, ValueError) as exc:
        raise ChipSyncError("invalid_trade_date") from exc
    if parsed.isoformat() != text:
        raise ChipSyncError("noncanonical_trade_date")
    return text


def _finite_or_none(value: object, field: str) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ChipSyncError("invalid_numeric_value:" + field)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ChipSyncError("invalid_numeric_value:" + field) from exc
    if not math.isfinite(number):
        raise ChipSyncError("nonfinite_numeric_value:" + field)
    return number


def validate_payload(payload: Mapping[str, object], expected_trade_date: str,
                     expected_symbols: Sequence[str]) -> tuple[str, list[tuple]]:
    """Validate one complete identity set; missing measurements remain NULL.

    Exact symbol coverage is required so a truncated payload can never be
    mistaken for a complete market snapshot. Individual absent matrix cells
    are retained as SQL NULL and counted as unknown, never converted to zero.
    """
    if not isinstance(payload, Mapping) or payload.get("schema") != SCHEMA:
        raise ChipSyncError("invalid_payload_schema")
    day = _iso_day(payload.get("trade_date"))
    expected = _iso_day(expected_trade_date)
    if day != expected:
        raise ChipSyncError("source_date_not_expected_trading_date")

    symbols = [str(symbol).strip() for symbol in expected_symbols]
    if not symbols or any(not symbol for symbol in symbols) or len(set(symbols)) != len(symbols):
        raise ChipSyncError("invalid_expected_symbol_universe")
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        raise ChipSyncError("invalid_rows")

    expected_set = set(symbols)
    seen: set[str] = set()
    values: dict[str, tuple] = {}
    for raw in raw_rows:
        if not isinstance(raw, Mapping):
            raise ChipSyncError("invalid_row")
        sid = str(raw.get("stock_id") or "").strip()
        if not sid or sid in seen:
            raise ChipSyncError("empty_or_duplicate_stock_id")
        seen.add(sid)
        if sid not in expected_set:
            raise ChipSyncError("unexpected_stock_id")
        row_day = _iso_day(raw.get("trade_date"))
        if row_day != day:
            raise ChipSyncError("mixed_trade_dates")
        values[sid] = tuple(_finite_or_none(raw.get(field), field) for field in FIELDS)
    if seen != expected_set:
        raise ChipSyncError("symbol_coverage_incomplete")

    return day, [(sid, day, *values[sid]) for sid in symbols]


def payload_from_matrices(trade_date: str, symbols: Sequence[str],
                          matrices: Mapping[str, object]) -> tuple[dict, dict]:
    """Project three date-by-symbol matrices onto the recognition universe.

    Matrix objects may be pandas-like (``index``, ``columns``, ``loc``) or a
    mapping keyed by (trade_date, stock_id). No matrix copy is made.
    """
    day = _iso_day(trade_date)
    if set(matrices) != set(FIELDS):
        raise ChipSyncError("matrix_field_set_mismatch")
    ids = [str(item).strip() for item in symbols]
    if not ids or any(not item for item in ids) or len(set(ids)) != len(ids):
        raise ChipSyncError("invalid_expected_symbol_universe")

    coverage = {field: {"symbols": len(ids), "valid": 0, "missing": 0}
                for field in FIELDS}
    lookups: dict[str, dict[str, object]] = {}
    for field, matrix in matrices.items():
        if isinstance(matrix, Mapping):
            lookup = {}
            for sid in ids:
                lookup[sid] = matrix.get((day, sid))
        else:
            index_days = [_iso_day(item) for item in matrix.index]
            if index_days.count(day) != 1:
                raise ChipSyncError("matrix_date_missing_or_ambiguous")
            column_ids = [str(item).strip() for item in matrix.columns]
            if len(set(column_ids)) != len(column_ids):
                raise ChipSyncError("matrix_symbol_columns_ambiguous")
            position = index_days.index(day)
            column_positions = {sid: pos for pos, sid in enumerate(column_ids)}
            lookup = {}
            for sid in ids:
                if sid not in column_positions:
                    lookup[sid] = None
                else:
                    lookup[sid] = matrix.iloc[position, column_positions[sid]]
        lookups[field] = lookup

    rows = []
    for sid in ids:
        row = {"stock_id": sid, "trade_date": day}
        for field in FIELDS:
            value = _finite_or_none(lookups[field].get(sid), field)
            row[field] = value
            coverage[field]["valid" if value is not None else "missing"] += 1
        rows.append(row)
    return {"schema": SCHEMA, "trade_date": day, "rows": rows}, coverage


def _connect_existing_rw(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise ChipSyncError("target_database_missing")
    uri = path.resolve().as_uri() + "?mode=rw"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=10000")
        return conn
    except sqlite3.Error as exc:
        raise ChipSyncError("target_database_unavailable") from exc


def sync_latest(db_path: str | Path, payload: Mapping[str, object],
                expected_trade_date: str, expected_symbols: Sequence[str]) -> dict:
    """Atomically upsert a validated snapshot into an existing SQLite file.

    Older incoming dates and malformed/incomplete universes fail before any
    write. A newer date already stored in any row also rejects the whole batch.
    Table creation and all upserts share one transaction. No history is kept.
    """
    day, rows = validate_payload(payload, expected_trade_date, expected_symbols)
    conn = _connect_existing_rw(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS chip_concentration_latest ("
            "stock_id TEXT PRIMARY KEY NOT NULL,"
            "trade_date TEXT NOT NULL,"
            "concentration_1d REAL NULL,"
            "concentration_3d REAL NULL,"
            "concentration_5d REAL NULL)"
        )
        columns = tuple(r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})"))
        if columns != COLUMNS:
            raise ChipSyncError("target_table_schema_mismatch")
        newest = conn.execute(f"SELECT MAX(trade_date) FROM {TABLE}").fetchone()[0]
        if newest and day < newest:
            raise ChipSyncError("refuse_stale_overwrite")
        conn.executemany(
            f"INSERT INTO {TABLE} ({','.join(COLUMNS)}) VALUES (?,?,?,?,?) "
            "ON CONFLICT(stock_id) DO UPDATE SET "
            "trade_date=excluded.trade_date, "
            "concentration_1d=excluded.concentration_1d, "
            "concentration_3d=excluded.concentration_3d, "
            "concentration_5d=excluded.concentration_5d "
            f"WHERE excluded.trade_date >= {TABLE}.trade_date",
            rows,
        )
        conn.commit()
        return {
            "status": "PASS",
            "trade_date": day,
            "rows_received": len(rows),
            "rows_stored": len(rows),
            "unknown_cells": sum(value is None for row in rows for value in row[2:]),
        }
    except ChipSyncError:
        if conn.in_transaction:
            conn.rollback()
        raise
    except sqlite3.Error as exc:
        if conn.in_transaction:
            conn.rollback()
        raise ChipSyncError("sqlite_transaction_failed") from exc
    finally:
        conn.close()


def encode_transport_payload(payload: Mapping[str, object]) -> bytes:
    """Stable compact encoding for synthetic transport-contract tests."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def decode_transport_payload(raw: bytes) -> dict:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ChipSyncError("invalid_transport_payload") from exc
    if not isinstance(payload, dict):
        raise ChipSyncError("invalid_transport_payload")
    return payload

