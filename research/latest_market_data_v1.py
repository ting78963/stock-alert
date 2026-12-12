"""Build Actions-side latest result packages and apply them on Render.

Historical revenue remains in the private Actions-side history database. The
Render adapter accepts only one current row per F10 symbol and does not
recalculate indicators or retain a revenue history.
"""
from __future__ import annotations

from datetime import date
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from contextlib import closing
from typing import Mapping, Sequence

from research.month_revenue_daily_v1 import acquisition_day_number, validate_symbols

REVENUE_SCHEMA = "month_revenue_latest_v1"
REVENUE_TABLE = "stock_month_revenue_latest"
REVENUE_FIELDS = (
    "stock_id", "revenue_period", "revenue", "yoy_pct", "mom_pct",
    "months_high", "high_since_2013", "first_observed_date", "day_n",
    "data_updated_date", "source",
)
CHIP_TABLE = "chip_concentration_latest"


class LatestDataError(ValueError):
    """Sanitized latest-data package or SQLite failure."""


def _day(value: object) -> str:
    try:
        parsed = date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise LatestDataError("invalid_data_date") from None
    if parsed.isoformat() != str(value):
        raise LatestDataError("noncanonical_data_date")
    return parsed.isoformat()


def _symbols_hash(symbols: Sequence[str]) -> str:
    return hashlib.sha256(("\n".join(symbols) + "\n").encode("ascii")).hexdigest()


def _finite_or_none(value: object, field: str):
    if value is None:
        return None
    if isinstance(value, bool):
        raise LatestDataError("invalid_numeric_field:" + field)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise LatestDataError("invalid_numeric_field:" + field) from None
    if not math.isfinite(number):
        raise LatestDataError("invalid_numeric_field:" + field)
    return number


def build_revenue_latest(history_db: str | Path, symbols: Sequence[str],
                         as_of_date: str, *, history_start: str = "2013-01") -> dict:
    """Calculate exactly one latest row per F10 symbol on the Actions side.

    A 2013-record-high flag is NULL unless each month from 2013-01 through the
    stock's latest available period exists. A gap or partial backfill is never
    represented as a negative or positive record-high result.
    """
    ids = validate_symbols(symbols)
    day = _day(as_of_date)
    try:
        start_y, start_m = (int(x) for x in history_start.split("-", 1))
        if start_y != 2013 or not 1 <= start_m <= 12:
            raise ValueError
        start_index = start_y * 12 + start_m - 1
    except (AttributeError, TypeError, ValueError):
        raise LatestDataError("invalid_history_start") from None
    path = Path(history_db)
    if not path.is_file():
        raise LatestDataError("history_database_missing")
    uri = path.resolve().as_uri() + "?mode=ro"
    rows_by_id = {}
    completeness_by_id = {}
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
            columns = {r[1] for r in conn.execute(f"PRAGMA table_info(stock_month_revenue)")}
            needed = {"stock_id", "revenue_year", "revenue_month", "provider_date", "revenue",
                      "yoy_pct", "mom_pct", "months_high", "first_observed_date", "source"}
            if not needed.issubset(columns):
                raise LatestDataError("history_schema_incomplete")
            marks = ",".join("?" for _ in ids)
            latest_rows = conn.execute(f"""
              WITH ordered AS (
                SELECT stock_id,revenue_year,revenue_month,provider_date,revenue,yoy_pct,mom_pct,
                       months_high,first_observed_date,source,
                       ROW_NUMBER() OVER(PARTITION BY stock_id
                         ORDER BY revenue_year DESC,revenue_month DESC) AS rank_n
                FROM stock_month_revenue WHERE stock_id IN ({marks}) AND provider_date<=?
              ) SELECT stock_id,revenue_year,revenue_month,provider_date,revenue,yoy_pct,mom_pct,
                       months_high,first_observed_date,source
                FROM ordered WHERE rank_n=1
            """, (*ids, day)).fetchall()
            for row in latest_rows:
                rows_by_id[str(row[0])] = row

            completeness = conn.execute(f"""
              WITH latest AS (
                SELECT stock_id,MAX(revenue_year*12+revenue_month-1) AS latest_idx
                FROM stock_month_revenue WHERE stock_id IN ({marks}) AND provider_date<=? GROUP BY stock_id
              ), scoped AS (
                SELECT r.stock_id,r.revenue_year*12+r.revenue_month-1 AS p,r.revenue,l.latest_idx
                FROM stock_month_revenue r JOIN latest l USING(stock_id)
                WHERE r.stock_id IN ({marks}) AND r.revenue_year*12+r.revenue_month-1>=?
                  AND r.provider_date<=?
              ) SELECT stock_id,COUNT(DISTINCT p),MIN(p),MAX(p),MAX(CASE WHEN p<latest_idx THEN revenue END),
                       MAX(CASE WHEN p=latest_idx THEN revenue END),MAX(latest_idx)
                FROM scoped GROUP BY stock_id
            """, (*ids, day, *ids, start_index, day)).fetchall()
            for row in completeness:
                completeness_by_id[str(row[0])] = row[1:]
    except LatestDataError:
        raise
    except sqlite3.Error:
        raise LatestDataError("history_database_read_failed") from None

    output_rows = []
    for sid in ids:
        source_row = rows_by_id.get(sid)
        if source_row is None:
            output_rows.append({
                "stock_id": sid, "revenue_period": None, "revenue": None,
                "yoy_pct": None, "mom_pct": None, "months_high": None,
                "high_since_2013": None, "first_observed_date": None, "day_n": None,
                "data_updated_date": day, "source": None,
            })
            continue
        sid0, year, month, provider_date, revenue, yoy, mom, months_high, first_day, source = source_row
        latest_index = int(year) * 12 + int(month) - 1
        period = f"{int(year):04d}-{int(month):02d}"
        try:
            provider_day = _day(provider_date)
            first_day = _day(first_day) if first_day is not None else None
        except LatestDataError:
            raise LatestDataError("history_row_date_invalid") from None
        next_year = int(year) + (1 if int(month) == 12 else 0)
        next_month = 1 if int(month) == 12 else int(month) + 1
        if provider_day != f"{next_year:04d}-{next_month:02d}-01":
            raise LatestDataError("history_period_date_mismatch")
        if first_day and first_day > day:
            raise LatestDataError("first_observed_date_in_future")
        complete = completeness_by_id.get(sid)
        all_time_high = None
        if complete is not None:
            count, minimum, maximum, previous_max, latest_value, max_index = complete
            expected_count = latest_index - start_index + 1
            if (int(count) == expected_count and int(minimum) == start_index
                    and int(maximum) == latest_index and int(max_index) == latest_index
                    and previous_max is not None and latest_value is not None):
                all_time_high = float(latest_value) >= float(previous_max)
        output_rows.append({
            "stock_id": str(sid0), "revenue_period": period,
            "revenue": _finite_or_none(revenue, "revenue"),
            "yoy_pct": _finite_or_none(yoy, "yoy_pct"),
            "mom_pct": _finite_or_none(mom, "mom_pct"),
            "months_high": int(months_high) if months_high is not None else None,
            "high_since_2013": all_time_high,
            "first_observed_date": first_day,
            "day_n": acquisition_day_number(first_day, day),
            "data_updated_date": day,
            "source": str(source) if source else None,
        })
    rows_raw = json.dumps(output_rows, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    return {
        "schema": REVENUE_SCHEMA, "data_class": "PROVIDER_SNAPSHOT",
        "data_updated_date": day, "history_start": history_start,
        "f10_symbol_count": len(ids), "f10_symbols_sha256": _symbols_hash(ids),
        "rows_sha256": hashlib.sha256(rows_raw).hexdigest(), "rows": output_rows,
    }


def encode_revenue_latest(payload: Mapping) -> bytes:
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        raise LatestDataError("revenue_payload_encode_failed") from None


def validate_revenue_latest(payload: Mapping, expected_date: str,
                            expected_symbols: Sequence[str]) -> list[tuple]:
    ids = validate_symbols(expected_symbols)
    day = _day(expected_date)
    if (not isinstance(payload, Mapping) or payload.get("schema") != REVENUE_SCHEMA
            or payload.get("data_class") != "PROVIDER_SNAPSHOT"
            or payload.get("data_updated_date") != day
            or payload.get("f10_symbol_count") != len(ids)
            or payload.get("f10_symbols_sha256") != _symbols_hash(ids)):
        raise LatestDataError("revenue_package_identity_mismatch")
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list) or len(raw_rows) != len(ids):
        raise LatestDataError("revenue_package_row_count_mismatch")
    canonical = json.dumps(raw_rows, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), allow_nan=False).encode("utf-8")
    if payload.get("rows_sha256") != hashlib.sha256(canonical).hexdigest():
        raise LatestDataError("revenue_package_hash_mismatch")
    expected_set = set(ids)
    seen = set()
    validated = []
    for row in raw_rows:
        if not isinstance(row, Mapping) or set(row) != set(REVENUE_FIELDS):
            raise LatestDataError("revenue_row_schema_invalid")
        sid = str(row.get("stock_id") or "")
        if sid not in expected_set or sid in seen:
            raise LatestDataError("revenue_symbol_set_invalid")
        seen.add(sid)
        if _day(row.get("data_updated_date")) != day:
            raise LatestDataError("revenue_row_date_mismatch")
        period = row.get("revenue_period")
        if period is not None:
            try:
                year, month = (int(x) for x in str(period).split("-", 1))
                if year < 2013 or not 1 <= month <= 12:
                    raise ValueError
                if year * 12 + month - 1 > date.fromisoformat(day).year * 12 + date.fromisoformat(day).month - 1:
                    raise ValueError
            except (TypeError, ValueError):
                raise LatestDataError("revenue_period_invalid") from None
        first = row.get("first_observed_date")
        if first is not None:
            first = _day(first)
            if first > day:
                raise LatestDataError("first_observed_date_in_future")
        day_n = row.get("day_n")
        expected_day_n = acquisition_day_number(first, day)
        if isinstance(day_n, bool) or day_n != expected_day_n:
            raise LatestDataError("revenue_day_n_mismatch")
        high = row.get("high_since_2013")
        if high is not None and not isinstance(high, bool):
            raise LatestDataError("revenue_high_flag_invalid")
        source = row.get("source")
        if source is not None and (not isinstance(source, str) or not (
                source.startswith("MOPS_T21_") or source in {"FinMind", "LEGACY_UNVERIFIED"})):
            raise LatestDataError("revenue_source_invalid")
        numeric = tuple(_finite_or_none(row.get(key), key) for key in
                        ("revenue", "yoy_pct", "mom_pct"))
        months_high = row.get("months_high")
        if months_high is not None and (isinstance(months_high, bool) or
                                        not isinstance(months_high, int) or months_high < 0):
            raise LatestDataError("months_high_invalid")
        if period is None and any(value is not None for value in (*numeric, months_high, high, first, day_n, source)):
            raise LatestDataError("empty_revenue_row_has_values")
        validated.append((sid, period, *numeric, months_high,
                          int(high) if high is not None else None, first,
                          day_n, day, source))
    if seen != expected_set:
        raise LatestDataError("revenue_symbol_coverage_incomplete")
    return validated


def sync_revenue_latest(db_path: str | Path, payload: Mapping, expected_date: str,
                        expected_symbols: Sequence[str]) -> dict:
    """Atomically replace the Render-side latest-only revenue table."""
    rows = validate_revenue_latest(payload, expected_date, expected_symbols)
    path = Path(db_path)
    if not path.is_file():
        raise LatestDataError("target_database_missing")
    try:
        with closing(sqlite3.connect(str(path), timeout=10, isolation_level=None)) as conn:
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(f"""CREATE TABLE IF NOT EXISTS {REVENUE_TABLE}(
                stock_id TEXT PRIMARY KEY NOT NULL,
                revenue_period TEXT NULL,
                revenue REAL NULL,
                yoy_pct REAL NULL,
                mom_pct REAL NULL,
                months_high INTEGER NULL,
                high_since_2013 INTEGER NULL CHECK(high_since_2013 IN (0,1) OR high_since_2013 IS NULL),
                first_observed_date TEXT NULL,
                day_n INTEGER NULL,
                data_updated_date TEXT NOT NULL,
                source TEXT NULL
            )""")
            newest = conn.execute(f"SELECT MAX(data_updated_date) FROM {REVENUE_TABLE}").fetchone()[0]
            incoming = payload["data_updated_date"]
            if newest and incoming < newest:
                raise LatestDataError("refuse_stale_revenue_package")
            ids = [row[0] for row in rows]
            marks = ",".join("?" for _ in ids)
            # Only a changed latest business value qualifies; refresh date,
            # source and day_n (elapsed calendar days) are not new filings.
            previous = {r[0]: r[1:] for r in conn.execute(
                f"SELECT stock_id,revenue_period,revenue,yoy_pct,mom_pct,"
                f"months_high,high_since_2013 FROM {REVENUE_TABLE} "
                f"WHERE stock_id IN ({marks})", ids)}
            previous_periods = {stock: values[0] for stock, values in previous.items()}
            changed_count = sum(
                1 for row in rows
                if (old := previous.get(row[0])) != row[1:7]
                and (row[1] is not None or (old is not None and old[0] is not None))
            )
            conn.executemany(f"""INSERT INTO {REVENUE_TABLE} VALUES(?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(stock_id) DO UPDATE SET
                revenue_period=excluded.revenue_period,revenue=excluded.revenue,
                yoy_pct=excluded.yoy_pct,mom_pct=excluded.mom_pct,
                months_high=excluded.months_high,high_since_2013=excluded.high_since_2013,
                first_observed_date=CASE
                  WHEN excluded.revenue_period IS NOT {REVENUE_TABLE}.revenue_period
                  THEN excluded.first_observed_date
                  ELSE COALESCE({REVENUE_TABLE}.first_observed_date,excluded.first_observed_date)
                END,
                day_n=excluded.day_n,data_updated_date=excluded.data_updated_date,source=excluded.source
              WHERE excluded.data_updated_date >= {REVENUE_TABLE}.data_updated_date""", rows)
            ids = [row[0] for row in rows]
            marks = ",".join("?" for _ in ids)
            conn.execute(f"DELETE FROM {REVENUE_TABLE} WHERE stock_id NOT IN ({marks})", ids)
            conn.commit()
            periods = [row[1] for row in rows if row[1] is not None]
            period_counts = {}
            for period in periods:
                period_counts[period] = period_counts.get(period, 0) + 1
            new_period_count = sum(
                1 for row in rows if row[1] is not None
                and (previous_periods.get(row[0]) is None
                     or row[1] > previous_periods[row[0]])
                and row[7] == incoming
            )
            return {"status": "PASS", "rows_written": len(rows),
                    "symbols": len(rows), "updated": len(periods),
                    "pending": len(rows) - len(periods),
                    "missing_count": len(rows) - len(periods),
                    "target_period": max(periods) if periods else None,
                    "period_counts": dict(sorted(period_counts.items())),
                    "new_period_count": new_period_count,
                    "changed_count": changed_count,
                    "data_updated_date": incoming, "table": REVENUE_TABLE}
    except LatestDataError:
        raise
    except sqlite3.Error:
        raise LatestDataError("revenue_latest_sqlite_sync_failed") from None


def pull_latest_revenue_artifact_and_sync(db_path: str | Path, f10_db_path: str | Path,
                                         repo: str, artifact_name: str, token: str,
                                         expected_date: str, *, branch: str | None = None,
                                         artifact_member: str = "month_revenue_latest.json",
                                         timeout: float = 30, opener=None) -> dict:
    """Download one current JSON result artifact; never transfer history to Render."""
    import zipfile
    from io import BytesIO
    from research.snowyowl_chip_artifact_transport_v1 import (
        ArtifactTransportError, latest_artifact_id,
    )
    from research.month_revenue_artifact_v1 import RevenueArtifactError, download_archive
    from research.snowyowl_chip_sync_v1 import load_f10_symbols

    try:
        symbols = load_f10_symbols(f10_db_path)
        artifact_id = latest_artifact_id(repo, artifact_name, token, branch, timeout, opener)
        raw = download_archive(repo, artifact_id, token, timeout=timeout, opener=opener)
        with zipfile.ZipFile(BytesIO(raw), "r") as archive:
            members = [x for x in archive.infolist() if not x.is_dir()]
            if len(members) != 1 or members[0].filename != artifact_member:
                raise LatestDataError("revenue_artifact_member_invalid")
            if members[0].file_size > 4 * 1024 * 1024:
                raise LatestDataError("revenue_artifact_size_limit")
            payload_raw = archive.read(members[0])
        payload = json.loads(payload_raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise LatestDataError("revenue_artifact_payload_invalid")
        result = sync_revenue_latest(db_path, payload, expected_date, symbols)
        return {**result, "artifact_id": artifact_id, "artifact_bytes": len(raw),
                "payload_bytes": len(payload_raw)}
    except (LatestDataError, ArtifactTransportError, RevenueArtifactError):
        raise
    except (zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError):
        raise LatestDataError("revenue_artifact_payload_invalid") from None
    except Exception:
        raise LatestDataError("revenue_artifact_or_sync_failed") from None
