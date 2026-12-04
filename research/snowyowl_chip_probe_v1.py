"""One-shot SnowyOwl MSMP chip-concentration probe for GitHub Actions.

Reads one matrix at a time. It prints aggregate shape/coverage and the
requested 2330 comparison only; it never writes or uploads source matrices.
"""
from __future__ import annotations

import contextlib
import gc
import importlib.metadata
import json
import logging
import math
import os
import shutil
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

try:
    import resource
except ImportError:  # Windows development/test host; production probe runs on Ubuntu.
    resource = None

TABLE = "其他_籌碼集中"
TARGET_DATE = "2026-12-04"
SYMBOL = "2330"
FIELDS = (
    ("籌碼集中度_1日", -7.75),
    ("籌碼集中度_3日", 3.75),
    ("籌碼集中度_5日", 5.59),
)


class ProbeFailure(Exception):
    """A sanitized failure marker; never stores or exposes exception text."""

    def __init__(self, stage, error_type):
        super().__init__(stage, error_type)
        self.stage = stage
        self.error_type = error_type


def _date_text(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if hasattr(value, "date"):
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def _number(value):
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _current_rss_bytes():
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _peak_rss_bytes():
    # Linux ru_maxrss is reported in KiB.
    if resource is None:
        return None
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024


def _tree_bytes(root):
    total = 0
    try:
        for base, _, names in os.walk(root):
            for name in names:
                try:
                    total += (Path(base) / name).stat().st_size
                except OSError:
                    continue
    except OSError:
        return None
    return total


def _find_symbol_column(columns, symbol=SYMBOL):
    matches = [column for column in columns if str(column).strip() == symbol]
    return matches[0] if len(matches) == 1 else None


def inspect_matrix(matrix, expected_value, target_date=TARGET_DATE, symbol=SYMBOL):
    """Summarize a pandas-compatible date-by-symbol matrix without copying it."""
    shape = tuple(int(x) for x in matrix.shape)
    if len(shape) != 2 or not shape[0] or not shape[1]:
        return {"status": "EMPTY_OR_INVALID_MATRIX", "shape": shape}

    index = list(matrix.index)
    dates = [_date_text(x) for x in index]
    date_counts = {}
    for day in dates:
        date_counts[day] = date_counts.get(day, 0) + 1
    latest_date = max(dates)
    earliest_date = min(dates)
    latest_positions = [i for i, day in enumerate(dates) if day == latest_date]
    duplicate_date_n = sum(n - 1 for n in date_counts.values() if n > 1)

    column_counts = matrix.count(axis=0)
    covered_columns = int((column_counts > 0).sum())
    non_null_cells = int(column_counts.sum())
    latest_valid_symbols = None
    if len(latest_positions) == 1:
        latest_valid_symbols = int(matrix.iloc[latest_positions[0]].count())

    column = _find_symbol_column(matrix.columns, symbol)
    symbol_last_valid_date = None
    target_status = "SYMBOL_COLUMN_MISSING" if column is None else "TARGET_DATE_NOT_AVAILABLE"
    actual = None
    delta = None
    matches = None
    if column is not None:
        symbol_series = matrix[column]
        last_index = symbol_series.last_valid_index()
        if last_index is not None:
            symbol_last_valid_date = _date_text(last_index)
        target_positions = [i for i, day in enumerate(dates) if day == target_date]
        if len(target_positions) > 1:
            target_status = "TARGET_DATE_DUPLICATE_AMBIGUOUS"
        elif len(target_positions) == 1:
            actual = _number(matrix.iloc[target_positions[0]][column])
            target_status = "TARGET_VALUE_MISSING" if actual is None else "OK"
            if actual is not None:
                delta = actual - expected_value
                matches = abs(delta) <= 0.01

    return {
        "status": "OK",
        "shape": shape,
        "history_start": earliest_date,
        "history_end": latest_date,
        "duplicate_date_rows": duplicate_date_n,
        "covered_stock_columns": covered_columns,
        "non_null_cells": non_null_cells,
        "latest_date_valid_stocks": latest_valid_symbols,
        "symbol": symbol,
        "symbol_last_valid_date": symbol_last_valid_date,
        "benchmark_date": target_date,
        "benchmark_value": expected_value,
        "target_status": target_status,
        "actual_value": actual,
        "delta_vs_benchmark": delta,
        "matches_within_0_01": matches,
    }


def _login(account, password):
    import snowyowl

    previous_disable = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with open(os.devnull, "w", encoding="utf-8") as sink:
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                api = snowyowl.login(account, password)
    finally:
        logging.disable(previous_disable)
    if api is None or not hasattr(api, "MSMP"):
        raise RuntimeError("LOGIN_DID_NOT_RETURN_MSMP")
    return api, Path(snowyowl.__file__).resolve().parent


def run_probe():
    started = time.monotonic()
    account = os.environ.get("SNOWYOWL_ACCOUNT", "")
    password = os.environ.get("SNOWYOWL_PASSWORD", "")
    if not account or not password:
        print("STAGE=SECRETS STATUS=FAIL ERROR_TYPE=MissingSecret")
        print("OVERALL_STATUS=FAIL")
        return 1

    job_epoch = _number(os.environ.get("SNOWYOWL_JOB_START_EPOCH"))
    install_seconds = os.environ.get("SNOWYOWL_INSTALL_SECONDS", "UNKNOWN")
    print("SNOWYOWL CHIP PROBE v1")
    try:
        package_version = importlib.metadata.version("SnowyOwlStrategy")
    except Exception as exc:
        print("STAGE=PACKAGE_IMPORT STATUS=FAIL ERROR_TYPE=" + type(exc).__name__)
        print("OVERALL_STATUS=FAIL")
        return 1
    print("PACKAGE_VERSION=" + package_version)
    print("INSTALL_SECONDS=" + str(install_seconds))

    try:
        import snowyowl
    except Exception as exc:
        print("STAGE=PACKAGE_IMPORT STATUS=FAIL ERROR_TYPE=" + type(exc).__name__)
        print("OVERALL_STATUS=FAIL")
        return 1
    package_dir = Path(snowyowl.__file__).resolve().parent
    package_bytes_before_login = _tree_bytes(package_dir)
    login_started = time.monotonic()
    try:
        api, _ = _login(account, password)
    except Exception as exc:
        # Never echo exception text: third-party errors can contain credentials.
        print("STAGE=LOGIN STATUS=FAIL ERROR_TYPE=" + type(exc).__name__)
        print("OVERALL_STATUS=FAIL")
        return 1
    login_seconds = time.monotonic() - login_started
    print(f"LOGIN_STATUS=OK LOGIN_SECONDS={login_seconds:.3f}")

    for index, (field, expected) in enumerate(FIELDS, start=1):
        stage = f"MSMP_{index}D"
        matrix = None
        matrix_started = time.monotonic()
        try:
            with open(os.devnull, "w", encoding="utf-8") as sink:
                with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                    matrix = api.MSMP.get(TABLE, field)
            report = inspect_matrix(matrix, expected)
            report["field"] = field
            report["request_seconds"] = round(time.monotonic() - matrix_started, 3)
            report["rss_current_bytes"] = _current_rss_bytes()
            report["rss_peak_bytes"] = _peak_rss_bytes()
            print("MATRIX=" + json.dumps(report, ensure_ascii=False, sort_keys=True))
        except Exception as exc:
            # Fail fast: do not continue fetching matrices after a failed stage.
            print(f"STAGE={stage} STATUS=FAIL ERROR_TYPE={type(exc).__name__}")
            print("OVERALL_STATUS=FAIL")
            return 1
        finally:
            del matrix
            gc.collect()

    package_bytes_after = _tree_bytes(package_dir)
    package_growth = (package_bytes_after - package_bytes_before_login
                      if package_bytes_after is not None and package_bytes_before_login is not None else None)
    disk = shutil.disk_usage(Path.cwd())
    total_seconds = (time.time() - job_epoch) if job_epoch is not None else (time.monotonic() - started)
    print("RESOURCE_SUMMARY=" + json.dumps({
        "package_cache_dir_bytes_before_login": package_bytes_before_login,
        "package_cache_dir_bytes_after_login_and_reads": package_bytes_after,
        "package_dir_growth_bytes": package_growth,
        "runner_disk_used_bytes": disk.used,
        "runner_disk_free_bytes": disk.free,
        "rss_current_bytes": _current_rss_bytes(),
        "rss_peak_bytes": _peak_rss_bytes(),
        "total_seconds_including_install": round(total_seconds, 3),
    }, ensure_ascii=False, sort_keys=True))
    print("OVERALL_STATUS=PASS")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(run_probe())
    except Exception as exc:
        # Catch unexpected failures without exposing third-party exception text.
        print("STAGE=UNEXPECTED STATUS=FAIL ERROR_TYPE=" + type(exc).__name__)
        print("OVERALL_STATUS=FAIL")
        raise SystemExit(1)
