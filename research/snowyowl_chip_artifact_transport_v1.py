"""Bounded GitHub Actions Artifact pull adapter for SnowyOwl chip snapshots.

This module is an isolated transport experiment. It never contacts SnowyOwl,
never creates a database, and only writes through the existing chip-sync
adapter after artifact, payload, date, and symbol checks have passed.
"""
from __future__ import annotations

import argparse
from datetime import date
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import sys
import time
from typing import Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
import zipfile
from io import BytesIO

from research.snowyowl_chip_sync_v1 import (
    SCHEMA, ChipSyncError, decode_transport_payload, load_f10_symbols,
    project_provider_payload, sync_latest,
)

API = "https://api.github.com"
ARTIFACT_MEMBER = "chip_concentration_latest.json"
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_REDIRECTS = 5


class ArtifactTransportError(ValueError):
    """Sanitized failure; never includes headers, URLs, or upstream bodies."""


class _HTTPSRedirect(HTTPRedirectHandler):
    """Require HTTPS and do not forward Authorization across host redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urlsplit(req.full_url)
        new = urlsplit(newurl)
        if new.scheme != "https" or not new.hostname:
            raise ArtifactTransportError("insecure_artifact_redirect")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            raise ArtifactTransportError("artifact_redirect_rejected")
        if (old.hostname or "").lower() != (new.hostname or "").lower():
            redirected.remove_header("Authorization")
            redirected.unredirected_hdrs.pop("Authorization", None)
        return redirected


def _open_request(url: str, token: str, timeout: float,
                  opener=None):
    if urlsplit(url).scheme != "https":
        raise ArtifactTransportError("insecure_request_url")
    request = Request(url, headers={
        "Accept": "application/vnd.github+json, application/zip",
        "Authorization": "Bearer " + token,
        "User-Agent": "stock-alert-chip-artifact-pull/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        return (opener or build_opener(_HTTPSRedirect())).open(request, timeout=timeout)
    except HTTPError as exc:
        # Do not include the request URL, response body, or exception string.
        if exc.code in (401, 403, 404, 410, 429):
            raise ArtifactTransportError("github_artifact_http_" + str(exc.code)) from None
        raise ArtifactTransportError("github_artifact_http_error") from None
    except (URLError, TimeoutError, OSError):
        raise ArtifactTransportError("github_artifact_transport_error") from None


def _read_limited(response, limit: int) -> bytes:
    try:
        raw = response.read(limit + 1)
    except Exception:
        raise ArtifactTransportError("artifact_read_failed") from None
    if len(raw) > limit:
        raise ArtifactTransportError("artifact_size_limit_exceeded")
    return raw


def _api_json(url: str, token: str, timeout: float, opener=None) -> dict:
    with _open_request(url, token, timeout, opener) as response:
        raw = _read_limited(response, 1024 * 1024)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ArtifactTransportError("invalid_github_artifact_metadata") from None
    if not isinstance(value, dict):
        raise ArtifactTransportError("invalid_github_artifact_metadata")
    return value


def latest_artifact_id(repo: str, artifact_name: str, token: str,
                       branch: str | None = None, timeout: float = 20,
                       opener=None) -> int:
    """Find the newest non-expired artifact with the exact name (and branch)."""
    if not token or "/" not in repo or not artifact_name:
        raise ArtifactTransportError("artifact_lookup_configuration_invalid")
    query = urlencode({"name": artifact_name, "per_page": 100})
    url = f"{API}/repos/{repo}/actions/artifacts?{query}"
    data = _api_json(url, token, timeout, opener)
    artifacts = data.get("artifacts")
    if not isinstance(artifacts, list):
        raise ArtifactTransportError("artifact_list_missing")
    matches = []
    for item in artifacts:
        if not isinstance(item, dict) or item.get("name") != artifact_name:
            continue
        if item.get("expired") is True:
            continue
        run = item.get("workflow_run") or {}
        if branch is not None and run.get("head_branch") != branch:
            continue
        try:
            artifact_id = int(item["id"])
            size = int(item.get("size_in_bytes", 0))
        except (KeyError, TypeError, ValueError):
            continue
        if artifact_id <= 0 or size < 0 or size > MAX_ARCHIVE_BYTES:
            continue
        matches.append((str(item.get("created_at") or ""), artifact_id))
    if not matches:
        raise ArtifactTransportError("no_usable_artifact_found")
    return max(matches)[1]


def download_artifact_json(repo: str, artifact_id: int, token: str,
                           timeout: float = 30, opener=None) -> tuple[dict, int, int]:
    """Download one artifact ZIP in memory and require exactly one safe JSON file."""
    if not token or "/" not in repo or int(artifact_id) <= 0:
        raise ArtifactTransportError("artifact_download_configuration_invalid")
    url = f"{API}/repos/{repo}/actions/artifacts/{int(artifact_id)}/zip"
    with _open_request(url, token, timeout, opener) as response:
        archive_bytes = _read_limited(response, MAX_ARCHIVE_BYTES)
    try:
        with zipfile.ZipFile(BytesIO(archive_bytes), "r") as archive:
            members = [x for x in archive.infolist() if not x.is_dir()]
            if len(members) != 1 or members[0].filename != ARTIFACT_MEMBER:
                raise ArtifactTransportError("artifact_member_set_invalid")
            info = members[0]
            normalized = PurePosixPath(info.filename)
            if normalized.is_absolute() or ".." in normalized.parts:
                raise ArtifactTransportError("artifact_path_invalid")
            if info.file_size > MAX_JSON_BYTES:
                raise ArtifactTransportError("artifact_json_size_limit_exceeded")
            if info.compress_size == 0 and info.file_size > 0:
                raise ArtifactTransportError("artifact_compression_invalid")
            if info.compress_size and info.file_size / info.compress_size > 100:
                raise ArtifactTransportError("artifact_compression_ratio_exceeded")
            raw = archive.read(info)
    except ArtifactTransportError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError, KeyError):
        raise ArtifactTransportError("artifact_archive_invalid") from None
    try:
        payload = decode_transport_payload(raw)
    except ChipSyncError:
        raise ArtifactTransportError("artifact_payload_invalid") from None
    if payload.get("schema") != SCHEMA:
        raise ArtifactTransportError("artifact_payload_schema_invalid")
    return payload, len(archive_bytes), len(raw)


def pull_and_sync(db_path: str | Path, repo: str, artifact_name: str,
                  token: str, expected_trade_date: str,
                  expected_symbols: Sequence[str], branch: str | None = None,
                  required_data_class: str | None = None,
                  timeout: float = 30, opener=None) -> dict:
    """Pull newest matching artifact then atomically apply existing SQLite adapter."""
    artifact_id = latest_artifact_id(repo, artifact_name, token, branch, timeout, opener)
    return pull_artifact_id_and_sync(
        db_path, repo, artifact_id, token, expected_trade_date, expected_symbols,
        required_data_class, timeout, opener,
    )


def pull_artifact_id_and_sync(db_path: str | Path, repo: str, artifact_id: int,
                              token: str, expected_trade_date: str,
                              expected_symbols: Sequence[str],
                              required_data_class: str | None = None,
                              timeout: float = 30, opener=None) -> dict:
    """Pull a known artifact id and apply it through the existing SQLite adapter."""
    payload, archive_bytes, json_bytes = download_artifact_json(
        repo, artifact_id, token, timeout, opener
    )
    if required_data_class is not None and payload.get("data_class") != required_data_class:
        raise ArtifactTransportError("artifact_data_class_mismatch")
    result = sync_latest(db_path, payload, expected_trade_date, expected_symbols)
    return {**result, "artifact_id": artifact_id,
            "archive_bytes": archive_bytes, "json_bytes": json_bytes}


def pull_provider_artifact_and_sync(db_path: str | Path, f10_db_path: str | Path,
                                    repo: str, artifact_name: str, token: str,
                                    expected_trade_date: str,
                                    branch: str | None = None,
                                    timeout: float = 20, opener=None) -> dict:
    """Download a provider snapshot, project to live F10, then atomically sync.

    F10 is read-only and is not copied into a second maintained roster. The
    provider artifact may contain a larger SnowyOwl universe; only current F10
    members are persisted. A missing F10 member row rejects the whole batch,
    while missing concentration cells remain NULL.
    """
    symbols = load_f10_symbols(f10_db_path)
    artifact_id = latest_artifact_id(repo, artifact_name, token, branch, timeout, opener)
    raw, archive_bytes, json_bytes = download_artifact_json(
        repo, artifact_id, token, timeout, opener
    )
    projected, coverage = project_provider_payload(raw, expected_trade_date, symbols)
    result = sync_latest(db_path, projected, expected_trade_date, symbols)
    return {**result, "artifact_id": artifact_id,
            "archive_bytes": archive_bytes, "json_bytes": json_bytes,
            "f10_coverage": coverage}


def coverage_summary(rows: Sequence[Mapping[str, object]], symbol_count: int) -> dict:
    """Summarize projected F10 cells without converting NULL to zero."""
    fields = ("concentration_1d", "concentration_3d", "concentration_5d")
    valid = {field: sum(row.get(field) is not None for row in rows) for field in fields}
    return {
        "symbols": int(symbol_count),
        "valid": valid,
        "missing": {field: int(symbol_count) - count for field, count in valid.items()},
        "complete": sum(all(row.get(field) is not None for field in fields) for row in rows),
    }


def pull_latest_chip_artifact_and_sync(db_path: str | Path, f10_db_path: str | Path,
                                       repo: str, artifact_name: str, token: str,
                                       expected_trade_date: str,
                                       branch: str | None = None,
                                       timeout: float = 20, opener=None) -> dict:
    """Download an Actions-projected F10 result; Render only validates and stores it."""
    from research.snowyowl_chip_sync_v1 import validate_latest_package

    symbols = load_f10_symbols(f10_db_path)
    artifact_id = latest_artifact_id(repo, artifact_name, token, branch, timeout, opener)
    payload, archive_bytes, json_bytes = download_artifact_json(
        repo, artifact_id, token, timeout, opener
    )
    if payload.get("data_class") != "PROVIDER_SNAPSHOT":
        raise ArtifactTransportError("artifact_data_class_mismatch")
    validate_latest_package(payload, expected_trade_date, symbols)
    result = sync_latest(db_path, payload, expected_trade_date, symbols)
    coverage = coverage_summary(payload.get("rows", []), len(symbols))
    return {**result, "f10_coverage": coverage, "artifact_id": artifact_id,
            "archive_bytes": archive_bytes, "json_bytes": json_bytes}


def synthetic_payload(trade_date: str, count: int = 1447) -> dict:
    """Deterministic, explicitly synthetic transport fixture (never real market data)."""
    date.fromisoformat(trade_date)
    if count <= 0 or count > 5000:
        raise ValueError("synthetic_count_out_of_range")
    rows = []
    for number in range(count):
        stock_id = f"S{number + 1:04d}"
        rows.append({
            "stock_id": stock_id,
            "trade_date": trade_date,
            "concentration_1d": round(((number % 41) - 20) / 4, 2),
            "concentration_3d": round(((number % 61) - 30) / 3, 2),
            "concentration_5d": round(((number % 81) - 40) / 2, 2),
        })
    return {"schema": SCHEMA, "data_class": "SYNTHETIC_ONLY",
            "trade_date": trade_date, "rows": rows}


def create_empty_test_db(path: str | Path) -> None:
    """Create only an existing test DB file; sync_latest never creates databases."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(target) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS test_marker(value TEXT)")


def peak_rss_bytes() -> int | None:
    try:
        import resource
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux reports KiB; macOS reports bytes. GHA/Render Linux path is KiB.
        return int(value * 1024 if sys.platform.startswith("linux") else value)
    except (ImportError, OSError, AttributeError):
        if sys.platform != "win32":
            return None
        try:
            import ctypes
            from ctypes import wintypes

            class _Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t),
                            ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]

            counters = _Counters()
            counters.cb = ctypes.sizeof(counters)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(_Counters), wintypes.DWORD]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            process = kernel32.OpenProcess(0x0400, False, os.getpid())
            if not process:
                return None
            try:
                ok = psapi.GetProcessMemoryInfo(
                    process, ctypes.byref(counters), counters.cb)
                return int(counters.PeakWorkingSetSize) if ok else None
            finally:
                kernel32.CloseHandle(process)
        except (AttributeError, OSError, TypeError):
            return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("make-synthetic")
    gen.add_argument("--output", required=True)
    gen.add_argument("--trade-date", required=True)
    gen.add_argument("--count", type=int, default=1447)
    dbp = sub.add_parser("init-test-db")
    dbp.add_argument("--db", required=True)
    dbp.add_argument("--count", type=int, default=1447)
    sync = sub.add_parser("pull-and-sync")
    sync.add_argument("--db", required=True)
    sync.add_argument("--trade-date", required=True)
    sync.add_argument("--count", type=int, default=1447)
    sync.add_argument("--artifact-name", required=True)
    sync.add_argument("--artifact-id", type=int)
    sync.add_argument("--branch")
    sync.add_argument("--require-synthetic", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "make-synthetic":
            payload = synthetic_payload(args.trade_date, args.count)
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            Path(args.output).write_bytes(raw)
            print(json.dumps({"data_class": "SYNTHETIC_ONLY", "rows": args.count,
                              "json_bytes": len(raw)}, sort_keys=True))
            return 0
        if args.command == "init-test-db":
            create_empty_test_db(args.db)
            symbols = [f"S{i + 1:04d}" for i in range(args.count)]
            print(json.dumps({"test_database_initialized": True, "expected_symbols": len(symbols)}))
            return 0
        token = os.environ.get("GITHUB_TOKEN", "")
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        if not token or not repo:
            raise ArtifactTransportError("github_environment_missing")
        symbols = [f"S{i + 1:04d}" for i in range(args.count)]
        started = time.perf_counter()
        if args.artifact_id is not None:
            result = pull_artifact_id_and_sync(
                args.db, repo, args.artifact_id, token, args.trade_date, symbols,
                required_data_class="SYNTHETIC_ONLY" if args.require_synthetic else None,
            )
        else:
            result = pull_and_sync(
                args.db, repo, args.artifact_name, token, args.trade_date, symbols,
                branch=args.branch,
                required_data_class="SYNTHETIC_ONLY" if args.require_synthetic else None,
            )
        result.update({"elapsed_seconds": round(time.perf_counter() - started, 4),
                       "peak_rss_bytes": peak_rss_bytes(),
                       "data_class": "SYNTHETIC_ONLY" if args.require_synthetic else "PROVIDER_PAYLOAD"})
        print(json.dumps(result, sort_keys=True))
        return 0
    except (ArtifactTransportError, ChipSyncError, OSError, ValueError):
        # Keep stderr deliberately generic: no credential, URL, or response body.
        print("chip artifact transfer failed; see sanitized stage code in caller", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

