"""Read-only FinMind month-revenue pilot and temporary SQLite sizing probe.

No production database paths are used by default. The provider's date field is
validated against revenue_year/month; create_time is retained as a source field
but is not treated as an official publication timestamp.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from datetime import date
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

try:
    import resource
except ImportError:  # Windows local pilot
    resource = None

DATA_URL = "https://api.finmindtrade.com/api/v4/data"
DATASET = "TaiwanStockMonthRevenue"
EARLIEST = "2002-01-01"
SCHEMA = "month-revenue-pilot-v1"


class RevenuePilotError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _period_index(year: int, month: int) -> int:
    if year < 1900 or not 1 <= month <= 12:
        raise RevenuePilotError("invalid_revenue_period")
    return year * 12 + month - 1


def _period_from_index(index: int) -> tuple[int, int]:
    return index // 12, index % 12 + 1


def _next_month_first(year: int, month: int) -> str:
    y, m = (year + 1, 1) if month == 12 else (year, month + 1)
    return f"{y:04d}-{m:02d}-01"


def parse_provider_rows(stock_id: str, rows: object) -> tuple[list[dict], dict]:
    """Validate one API response and derive only requested revenue indicators."""
    sid = str(stock_id).strip()
    if not sid or not isinstance(rows, list):
        raise RevenuePilotError("invalid_response_rows")
    raw_by_period: dict[int, dict] = {}
    for row in rows:
        if not isinstance(row, dict) or str(row.get("stock_id", "")).strip() != sid:
            raise RevenuePilotError("stock_identity_mismatch")
        try:
            year, month = int(row["revenue_year"]), int(row["revenue_month"])
            idx = _period_index(year, month)
            provider_date = date.fromisoformat(str(row["date"]))
            revenue = float(row["revenue"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise RevenuePilotError("invalid_month_revenue_row") from None
        if not math.isfinite(revenue):
            raise RevenuePilotError("nonfinite_revenue")
        if provider_date.isoformat() != _next_month_first(year, month):
            raise RevenuePilotError("provider_date_period_mismatch")
        if idx in raw_by_period:
            raise RevenuePilotError("duplicate_revenue_period")
        raw_by_period[idx] = {
            "stock_id": sid,
            "revenue_year": year,
            "revenue_month": month,
            "period_index": idx,
            "provider_date": provider_date.isoformat(),
            "revenue": revenue,
            "create_time": str(row.get("create_time") or ""),
        }

    ordered = [raw_by_period[k] for k in sorted(raw_by_period)]
    by_period = {row["period_index"]: row["revenue"] for row in ordered}
    for row in ordered:
        idx, current = row["period_index"], row["revenue"]
        py, pm = _period_from_index(idx - 12)
        prev_year_idx = _period_index(py, pm)
        pmom_idx = idx - 1
        prev_year = by_period.get(prev_year_idx)
        prev_month = by_period.get(pmom_idx)
        row["yoy_pct"] = ((current / prev_year - 1.0) * 100.0
                           if prev_year is not None and prev_year > 0 else None)
        row["mom_pct"] = ((current / prev_month - 1.0) * 100.0
                           if prev_month is not None and prev_month > 0 else None)
        prior_periods = sorted(k for k in by_period if k < idx)
        months_high = 0
        cursor = idx - 1
        while cursor in by_period and by_period[cursor] < current:
            months_high += 1
            cursor -= 1
        # A missing immediate month makes the comparison unknown. If there is
        # a known equal/higher month before a gap, the consecutive high length
        # is exact; otherwise do not overstate an all-time high across a gap.
        if idx - 1 not in by_period:
            row["months_high"] = None
        elif cursor < min(prior_periods, default=idx) and months_high == len(prior_periods):
            row["months_high"] = months_high
        elif cursor in by_period:
            row["months_high"] = months_high
        else:
            row["months_high"] = None

    if ordered:
        first, last = ordered[0]["period_index"], ordered[-1]["period_index"]
        gaps = max(0, (last - first + 1) - len(ordered))
        first_y, first_m = _period_from_index(first)
        last_y, last_m = _period_from_index(last)
        span = {"first_period": f"{first_y:04d}-{first_m:02d}",
                "last_period": f"{last_y:04d}-{last_m:02d}", "gaps": gaps}
    else:
        span = {"first_period": None, "last_period": None, "gaps": 0}
    return ordered, span


def _get_rows(stock_id: str, start_date: str = EARLIEST, *, token: str = "",
              timeout: float = 20, opener=urlopen) -> list[dict]:
    params = urlencode({"dataset": DATASET, "data_id": stock_id,
                        "start_date": start_date})
    headers = {"User-Agent": "stock-alert-month-revenue-pilot/1.0",
               "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(DATA_URL + "?" + params, headers=headers)
    try:
        with opener(request, timeout=timeout) as response:
            status = int(response.status)
            raw = response.read()
    except HTTPError as exc:
        if exc.code in (401, 403, 429):
            raise RevenuePilotError(f"provider_http_{exc.code}") from None
        raise RevenuePilotError("provider_http_error") from None
    except (URLError, TimeoutError, OSError):
        raise RevenuePilotError("provider_transport_error") from None
    if status != 200:
        raise RevenuePilotError(f"provider_http_{status}")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RevenuePilotError("provider_invalid_json") from None
    if (not isinstance(payload, dict) or payload.get("status") != 200
            or not isinstance(payload.get("data"), list)):
        raise RevenuePilotError("provider_response_not_ok")
    return payload["data"]


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_month_revenue (
          stock_id TEXT NOT NULL,
          revenue_year INTEGER NOT NULL,
          revenue_month INTEGER NOT NULL CHECK(revenue_month BETWEEN 1 AND 12),
          provider_date TEXT NOT NULL,
          revenue REAL NOT NULL,
          yoy_pct REAL NULL,
          mom_pct REAL NULL,
          months_high INTEGER NULL,
          create_time TEXT NULL,
          first_observed_date TEXT NULL,
          source TEXT NOT NULL DEFAULT 'LEGACY_UNVERIFIED',
          PRIMARY KEY(stock_id, revenue_year, revenue_month)
        )
    """)
    # Upgrade an existing research/production table without replacing its rows.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(stock_month_revenue)")}
    if "first_observed_date" not in columns:
        conn.execute("ALTER TABLE stock_month_revenue ADD COLUMN first_observed_date TEXT NULL")
        columns.add("first_observed_date")
    if "source" not in columns:
        conn.execute("ALTER TABLE stock_month_revenue ADD COLUMN source TEXT NOT NULL DEFAULT 'LEGACY_UNVERIFIED'")


def _upsert(conn: sqlite3.Connection, rows: list[dict]) -> None:
    _create_schema(conn)
    conn.executemany("""
      INSERT INTO stock_month_revenue(
        stock_id,revenue_year,revenue_month,provider_date,revenue,yoy_pct,mom_pct,
        months_high,create_time,first_observed_date,source
      ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
      ON CONFLICT(stock_id,revenue_year,revenue_month) DO UPDATE SET
        provider_date=excluded.provider_date,revenue=excluded.revenue,
        yoy_pct=excluded.yoy_pct,mom_pct=excluded.mom_pct,
        months_high=excluded.months_high,create_time=excluded.create_time,
        first_observed_date=COALESCE(stock_month_revenue.first_observed_date,
                                     excluded.first_observed_date),
        source=excluded.source
    """, [
        (r["stock_id"], r["revenue_year"], r["revenue_month"], r["provider_date"],
         r["revenue"], r["yoy_pct"], r["mom_pct"], r["months_high"],
         r["create_time"] or None, r.get("first_observed_date"),
         r.get("source", "FinMind"))
        for r in rows
    ])


def _peak_rss_bytes() -> int | None:
    if os.name == "nt":
        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]
        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        handle = kernel32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return int(counters.PeakWorkingSetSize)
        return None
    try:
        if resource is None:
            return None
        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)
    except (AttributeError, OSError):
        return None


def run_pilot(symbols: list[str], db_path: str | Path, *, start_date: str = EARLIEST,
              token: str = "", timeout: float = 20, request_fn=_get_rows) -> dict:
    if len(symbols) != 10 or len(set(symbols)) != 10 or any(not str(s).isdigit() for s in symbols):
        raise RevenuePilotError("pilot_requires_10_unique_symbols")
    started = time.monotonic()
    symbol_summaries = []
    total_rows = 0
    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("BEGIN IMMEDIATE")
        _create_schema(conn)
        for sid in symbols:
            raw = request_fn(sid, start_date, token=token, timeout=timeout)
            normalized, span = parse_provider_rows(sid, raw)
            if not normalized:
                raise RevenuePilotError("empty_history_for_symbol")
            _upsert(conn, normalized)
            total_rows += len(normalized)
            symbol_summaries.append({"stock_id": sid, "rows": len(normalized), **span})
        conn.commit()
        rows_stored = conn.execute("SELECT COUNT(*) FROM stock_month_revenue").fetchone()[0]
        symbol_count = conn.execute("SELECT COUNT(DISTINCT stock_id) FROM stock_month_revenue").fetchone()[0]
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    path = Path(db_path)
    return {
        "status": "PASS", "dataset": DATASET,
        "symbols": len(symbols), "rows_received": total_rows,
        "rows_stored": rows_stored, "symbols_stored": symbol_count,
        "sqlite_bytes": path.stat().st_size,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "peak_rss_bytes": _peak_rss_bytes(),
        "symbol_summaries": symbol_summaries,
    }


def load_symbol_roster(path: str | Path) -> list[str]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    symbols = payload.get("symbols") if isinstance(payload, dict) else payload
    if not isinstance(symbols, list):
        raise RevenuePilotError("invalid_f10_symbol_roster")
    out = [str(s).strip() for s in symbols]
    if not out or any(not s.isdigit() for s in out) or len(out) != len(set(out)):
        raise RevenuePilotError("invalid_f10_symbol_roster")
    return sorted(out)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbols-file", required=True)
    parser.add_argument("--db", default="")
    parser.add_argument("--start-date", default=EARLIEST)
    args = parser.parse_args(argv)
    try:
        roster = load_symbol_roster(args.symbols_file)
        if len(roster) < 10:
            raise RevenuePilotError("f10_roster_under_10_symbols")
        token = os.environ.get("FINMIND_TOKEN", "").strip()
        if args.db:
            db_path = Path(args.db)
            summary = run_pilot(roster[:10], db_path, start_date=args.start_date, token=token)
            temp_dir = None
        else:
            temp_dir = tempfile.TemporaryDirectory(prefix="month-revenue-pilot-")
            db_path = Path(temp_dir.name) / "pilot.sqlite3"
            summary = run_pilot(roster[:10], db_path, start_date=args.start_date, token=token)
        print(json.dumps({k: v for k, v in summary.items() if k != "symbol_summaries"},
                         ensure_ascii=False, sort_keys=True))
        print(json.dumps({"symbol_summaries": summary["symbol_summaries"]},
                         ensure_ascii=False, sort_keys=True))
        if temp_dir is not None:
            temp_dir.cleanup()
        return 0
    except RevenuePilotError as exc:
        print(json.dumps({"status": "FAIL", "reason": exc.code}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
