"""Isolated MOPS monthly-revenue CSV source adapter.

Historical archive requests are disabled unless the operator has confirmed
permission for automated access to the specific archive route. Parsing and
observation comparison are offline and use only the existing revenue schema.
"""
from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import io
import os
from pathlib import Path
import shutil
import sqlite3
import time
from typing import Iterable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

START_PERIOD = "2013-01"
RESERVE_BYTES = 150 * 1024 * 1024
REQUESTS_PER_HOUR = 60
OPEN_DATA_URLS = {
    "sii": "https://mopsfin.twse.com.tw/opendata/t187ap05_L.csv",
    "otc": "https://mopsfin.twse.com.tw/opendata/t187ap05_O.csv",
}
ARCHIVE_BASE = "https://mopsov.twse.com.tw/nas/t21"
MARKET_PATH = {"sii": "sii", "otc": "otc"}


class MopsRevenueError(ValueError):
    pass


def normalize_period(value: object) -> str:
    """Accept ROC/Gregorian YYYY/MM, YYYY-MM and compact ROC YYYYMM forms."""
    raw = str(value or "").strip().replace("民國", "").replace("年", "/").replace("月", "")
    raw = raw.replace("／", "/").replace("－", "-")
    try:
        if "/" in raw or "-" in raw:
            sep = "/" if "/" in raw else "-"
            year_s, month_s = raw.split(sep, 1)
        elif raw.isdigit() and len(raw) in (5, 6):
            year_s, month_s = raw[:-2], raw[-2:]
        else:
            raise ValueError
        year, month = int(year_s), int(month_s)
        if year < 1900:
            year += 1911
        if year < 2013 or not 1 <= month <= 12:
            raise ValueError
    except (TypeError, ValueError):
        raise MopsRevenueError("invalid_revenue_period") from None
    return f"{year:04d}-{month:02d}"


def archive_csv_url(market: str, period: str, *, permission_confirmed: bool = False) -> str:
    if not permission_confirmed and os.environ.get("MOPS_ARCHIVE_AUTOMATION_APPROVED") != "1":
        raise MopsRevenueError("historical_archive_automation_not_confirmed")
    if market not in MARKET_PATH:
        raise MopsRevenueError("invalid_market")
    normalized = normalize_period(period)
    year, month = (int(x) for x in normalized.split("-"))
    roc = year - 1911
    return f"{ARCHIVE_BASE}/{MARKET_PATH[market]}/t21sc03_{roc}_{month}.csv"


def _decode_csv(raw: bytes | str) -> str:
    if isinstance(raw, str):
        return raw.lstrip("\ufeff")
    for encoding in ("utf-8-sig", "cp950", "big5"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise MopsRevenueError("unsupported_csv_encoding")


def _amount(value: object) -> int | None:
    text = str(value or "").strip().replace(",", "").replace("\u3000", "")
    if not text or text in {"-", "--", "N/A", "不適用"}:
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation:
        raise MopsRevenueError("invalid_revenue_amount") from None
    if not amount.is_finite():
        raise MopsRevenueError("invalid_revenue_amount")
    # MOPS monthly-revenue CSV reports in thousand NTD; DB uses NTD.
    return int(amount * 1000)


def parse_mops_csv(raw: bytes | str, *, expected_period: str, symbols: Iterable[str],
                   market: str, retrieved_on: str, source_url: str,
                   mark_first_observed: bool = False) -> dict:
    """Parse a single official board/month CSV; no absent symbol is zero-filled."""
    if market not in MARKET_PATH:
        raise MopsRevenueError("invalid_market")
    period = normalize_period(expected_period)
    try:
        date.fromisoformat(retrieved_on)
    except (TypeError, ValueError):
        raise MopsRevenueError("invalid_retrieval_date") from None
    allow = {str(x).strip() for x in symbols}
    if not allow or any(not x.isdigit() for x in allow):
        raise MopsRevenueError("invalid_f10_roster")
    text = _decode_csv(raw)
    reader = csv.reader(io.StringIO(text))
    header = None
    rows = []
    for row in reader:
        normalized_header = [str(x).strip().lstrip("\ufeff") for x in row]
        if "公司代號" in normalized_header and "資料年月" in normalized_header:
            header = normalized_header
            continue
        if header is None or not row:
            continue
        if len(row) < len(header):
            # Ignore blank/trailing lines only; malformed non-empty records fail.
            if any(str(x).strip() for x in row):
                raise MopsRevenueError("malformed_csv_row")
            continue
        item = dict(zip(header, row))
        stock_id = str(item.get("公司代號", "")).strip()
        if stock_id not in allow:
            continue
        row_period = normalize_period(item.get("資料年月"))
        if row_period != period:
            raise MopsRevenueError("csv_period_mismatch")
        amount = _amount(item.get("營業收入-當月營收"))
        if amount is None:
            # Missing/blank is not converted to zero and is not upserted.
            continue
        rows.append({
            "stock_id": stock_id,
            "revenue_year": int(period[:4]),
            "revenue_month": int(period[5:]),
            # Match the established revenue adapter's canonical period date.
            "provider_date": _next_month_first(int(period[:4]), int(period[5:])),
            "revenue": amount,
            "yoy_pct": _optional_percent(item.get("營業收入-去年同月增減(%)")),
            "mom_pct": _optional_percent(item.get("營業收入-上月比較增減(%)")),
            # These are derived after the row is merged with the symbol's
            # existing history by _recompute_symbol().
            "months_high": None,
            "create_time": None,
            "source": "MOPS_T21_CSV",
            # Historical backfills must not turn old revenue into Day 1.
            "first_observed_date": retrieved_on if mark_first_observed else None,
        })
    if header is None:
        raise MopsRevenueError("csv_header_missing")
    ids = [r["stock_id"] for r in rows]
    if len(ids) != len(set(ids)):
        raise MopsRevenueError("duplicate_stock_period")
    return {
        "period": period, "market": market, "rows": rows,
        "f10_count": len(allow), "valid_count": len(rows),
        "missing_count": len(allow) - len(set(ids)),
        "source_url": source_url,
        "retrieved_on": retrieved_on,
        "sha256": sha256(text.encode("utf-8")).hexdigest(),
        "provider_report_date": _find_report_date(text),
        "payload_bytes": len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8")),
    }


def _optional_percent(value: object) -> float | None:
    text = str(value or "").strip().replace("%", "").replace(",", "")
    if not text or text in {"-", "--"}:
        return None
    try:
        result = float(text)
    except ValueError:
        raise MopsRevenueError("invalid_growth_rate") from None
    if result != result or result in (float("inf"), float("-inf")):
        raise MopsRevenueError("invalid_growth_rate")
    return result


def _find_report_date(text: str) -> str | None:
    # Some MOPS exports include a preamble; do not infer a filing date from the
    # retrieval time. Preserve only an explicit table-level 出表日期 when present.
    for line in text.splitlines()[:8]:
        if "出表日期" in line:
            digits = "".join(ch for ch in line if ch.isdigit())
            if len(digits) >= 7:
                return digits[-7:]
    return None


def _next_month_first(year: int, month: int) -> str:
    if month == 12:
        return f"{year + 1:04d}-01-01"
    return f"{year:04d}-{month + 1:02d}-01"


def compare_observations(previous: Mapping[str, int], current: Mapping[str, int]) -> dict:
    """Compare two same-period per-symbol revenue snapshots."""
    before = {str(k): int(v) for k, v in previous.items()}
    after = {str(k): int(v) for k, v in current.items()}
    added = sorted(after.keys() - before.keys())
    corrected = sorted(k for k in before.keys() & after.keys() if before[k] != after[k])
    unchanged = sorted(k for k in before.keys() & after.keys() if before[k] == after[k])
    return {"added": added, "corrected": corrected, "unchanged": unchanged,
            "removed": sorted(before.keys() - after.keys())}


def enough_disk_for_merge(free_bytes: int, *, estimated_growth_bytes: int,
                          staging_bytes: int = 0, reserve_bytes: int = RESERVE_BYTES) -> bool:
    if min(free_bytes, estimated_growth_bytes, staging_bytes, reserve_bytes) < 0:
        return False
    return free_bytes - estimated_growth_bytes - staging_bytes >= reserve_bytes


def _ensure_candidate_schema(conn: sqlite3.Connection) -> None:
    from research.month_revenue_pilot_v1 import _create_schema
    _create_schema(conn)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(stock_month_revenue)")}
    if "source" not in columns:
        conn.execute("ALTER TABLE stock_month_revenue ADD COLUMN source TEXT NOT NULL DEFAULT 'LEGACY_UNVERIFIED'")
    conn.executescript("""
      CREATE TABLE IF NOT EXISTS mops_month_source_status(
        revenue_year INTEGER NOT NULL, revenue_month INTEGER NOT NULL,
        market TEXT NOT NULL CHECK(market IN ('sii','otc')),
        retrieved_on TEXT NOT NULL, provider_report_date TEXT NULL,
        row_count INTEGER NOT NULL, f10_count INTEGER NOT NULL,
        source_sha256 TEXT NOT NULL, source_url TEXT NOT NULL,
        PRIMARY KEY(revenue_year,revenue_month,market)
      );
      CREATE TABLE IF NOT EXISTS mops_month_request_log(
        request_id INTEGER PRIMARY KEY AUTOINCREMENT,
        requested_at_epoch REAL NOT NULL, market TEXT NOT NULL, period TEXT NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_mops_month_request_time
        ON mops_month_request_log(requested_at_epoch);
    """)


def _has_month_source(conn: sqlite3.Connection, period: str, market: str) -> bool:
    year, month = (int(x) for x in normalize_period(period).split("-"))
    row = conn.execute(
        "SELECT 1 FROM mops_month_source_status WHERE revenue_year=? AND revenue_month=? AND market=?",
        (year, month, market),
    ).fetchone()
    return row is not None


def _reserve_archive_request(conn: sqlite3.Connection, market: str, period: str,
                             *, now_fn=time.time, sleep_fn=time.sleep,
                             max_wait_seconds: float = 60.0) -> None:
    """Persistent one-minute pacing and rolling 60/hour cap with bounded wait."""
    started = float(now_fn())
    while True:
        now = float(now_fn())
        cutoff = now - 3600
        count, oldest, newest = conn.execute(
            "SELECT COUNT(*),MIN(requested_at_epoch),MAX(requested_at_epoch) "
            "FROM mops_month_request_log WHERE requested_at_epoch>?", (cutoff,)
        ).fetchone()
        spacing = max(0.0, float(newest) + 60.0 - now) if newest is not None else 0.0
        quota_wait = max(0.0, float(oldest) + 3600 - now + 0.05) if count >= REQUESTS_PER_HOUR else 0.0
        if count < REQUESTS_PER_HOUR and spacing <= 0:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO mops_month_request_log(requested_at_epoch,market,period) VALUES(?,?,?)",
                         (now, market, normalize_period(period)))
            conn.commit()
            return
        wait_for = max(0.1, spacing, quota_wait)
        if float(now_fn()) - started + wait_for > max_wait_seconds:
            raise MopsRevenueError("archive_rate_limit_wait_exceeds_run_window")
        sleep_fn(wait_for)


def fetch_archive_csv(market: str, period: str, *, timeout: float = 20,
                      permission_confirmed: bool = False, opener=urlopen) -> tuple[bytes, str]:
    url = archive_csv_url(market, period, permission_confirmed=permission_confirmed)
    request = Request(url, headers={"User-Agent": "stock-alert-month-revenue/1.0",
                                   "Accept": "text/csv,text/plain,*/*"})
    try:
        with opener(request, timeout=timeout) as response:
            status = int(response.status)
            payload = response.read()
    except HTTPError as exc:
        if exc.code in (401, 403, 429):
            raise MopsRevenueError(f"mops_http_{exc.code}") from None
        raise MopsRevenueError("mops_http_error") from None
    except (URLError, TimeoutError, OSError):
        raise MopsRevenueError("mops_transport_error") from None
    if status != 200:
        raise MopsRevenueError("mops_http_error")
    if not payload or payload[:64].lstrip().lower().startswith((b"<html", b"<!doctype")):
        raise MopsRevenueError("mops_non_csv_response")
    return payload, url


def merge_market_month(db_path: str | Path, parsed: Mapping, *,
                       estimated_growth_bytes: int = 1024 * 1024,
                       reserve_bytes: int = RESERVE_BYTES) -> dict:
    """Atomically upsert one verified market/month; absent F10 rows are retained."""
    period = normalize_period(parsed.get("period"))
    market = str(parsed.get("market", ""))
    if market not in MARKET_PATH or parsed.get("valid_count") != len(parsed.get("rows", [])):
        raise MopsRevenueError("invalid_parsed_month")
    path = Path(db_path)
    if not path.is_file():
        raise MopsRevenueError("staging_database_missing")
    free = shutil.disk_usage(path.parent).free
    payload_bytes = int(parsed.get("payload_bytes", 0))
    if not enough_disk_for_merge(free, estimated_growth_bytes=estimated_growth_bytes,
                                 staging_bytes=payload_bytes, reserve_bytes=reserve_bytes):
        raise MopsRevenueError("disk_reserve_would_be_breached")

    from research.month_revenue_daily_v1 import _recompute_symbol
    from research.month_revenue_pilot_v1 import _upsert
    conn = sqlite3.connect(str(path), timeout=20)
    try:
        _ensure_candidate_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        year, month = (int(x) for x in period.split("-"))
        source_name = f"MOPS_T21_{market.upper()}"
        # Same stock/period in both boards is valid only when the reported amount agrees.
        for row in parsed["rows"]:
            existing = conn.execute(
                "SELECT revenue,source FROM stock_month_revenue WHERE stock_id=? AND revenue_year=? AND revenue_month=?",
                (row["stock_id"], year, month),
            ).fetchone()
            if (existing and str(existing[1]).startswith("MOPS_T21_")
                    and str(existing[1]) != source_name
                    and int(existing[0]) != int(row["revenue"])):
                raise MopsRevenueError("cross_market_month_conflict")
            row["source"] = source_name
            # Historical backfill stays NULL; only the live monthly observer sets this.
            row.setdefault("first_observed_date", None)
        _upsert(conn, parsed["rows"])
        conn.executemany(
            "UPDATE stock_month_revenue SET source=? WHERE stock_id=? AND revenue_year=? AND revenue_month=?",
            [(source_name, row["stock_id"], year, month)
             for row in parsed["rows"]],
        )
        conn.execute("""INSERT INTO mops_month_source_status
          (revenue_year,revenue_month,market,retrieved_on,provider_report_date,row_count,
           f10_count,source_sha256,source_url) VALUES(?,?,?,?,?,?,?,?,?)
          ON CONFLICT(revenue_year,revenue_month,market) DO UPDATE SET
           retrieved_on=excluded.retrieved_on,provider_report_date=excluded.provider_report_date,
           row_count=excluded.row_count,f10_count=excluded.f10_count,
           source_sha256=excluded.source_sha256,source_url=excluded.source_url""",
          (year, month, market, parsed["retrieved_on"], parsed.get("provider_report_date"),
           len(parsed["rows"]), int(parsed["f10_count"]), parsed["sha256"], parsed["source_url"]))
        for sid in sorted({r["stock_id"] for r in parsed["rows"]}):
            _recompute_symbol(conn, sid)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"status": "PASS", "period": period, "market": market,
            "rows_upserted": len(parsed["rows"]),
            "missing_f10_rows": int(parsed["missing_count"]),
            "source": source_name}


def completed_archive_months(db_path: str | Path) -> list[str]:
    """Return periods with both board source files successfully committed."""
    with sqlite3.connect(str(db_path)) as conn:
        _ensure_candidate_schema(conn)
        rows = conn.execute("""SELECT revenue_year,revenue_month,COUNT(DISTINCT market)
          FROM mops_month_source_status GROUP BY revenue_year,revenue_month
          HAVING COUNT(DISTINCT market)=2 ORDER BY revenue_year,revenue_month""").fetchall()
    return [f"{int(y):04d}-{int(m):02d}" for y, m, _ in rows]
