"""Publish only the current F10 symbol roster to the private research repo.

The module is opt-in, bounded, and isolated from F10's own transaction and the
Worker restart gate. It never exports F10 rows, baselines, names, or the DB.
"""
from __future__ import annotations

from datetime import date
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import tempfile
from contextlib import closing
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

REPOSITORY = "ting78963/snowyowl-chip-probe-test"
BRANCH = "main"
ROSTER_PATH = "data/f10_roster.json"
API = "https://api.github.com"
TIMEOUT_SECONDS = 5
MAX_RESPONSE_BYTES = 256 * 1024
MAX_SYMBOLS = 10000


class RosterPublishError(ValueError):
    """Sanitized, credential-free publisher error."""


def _symbols_sha256(symbols: list[str]) -> str:
    return hashlib.sha256(("\n".join(symbols) + "\n").encode("ascii")).hexdigest()


def read_f10_roster(db_path: str | Path) -> list[str]:
    """Read current member IDs from the existing F10 DB in read-only mode."""
    path = Path(db_path)
    if not path.is_file():
        raise RosterPublishError("f10_database_missing")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=3)) as conn:
            symbols = [str(row[0]).strip() for row in
                       conn.execute("SELECT symbol FROM member ORDER BY symbol")]
    except sqlite3.Error:
        raise RosterPublishError("f10_member_read_failed") from None
    if (not symbols or len(symbols) > MAX_SYMBOLS or
            any(not sid or not sid.isdigit() for sid in symbols) or
            len(symbols) != len(set(symbols))):
        raise RosterPublishError("f10_member_set_invalid")
    return symbols


def build_roster_payload(db_path: str | Path, data_date: str) -> dict:
    try:
        day = date.fromisoformat(str(data_date)).isoformat()
    except (TypeError, ValueError):
        raise RosterPublishError("invalid_data_date") from None
    symbols = read_f10_roster(db_path)
    # Exact allowlist: no names, full F10 records, volumes, or database metadata.
    return {"data_date": day, "symbols": symbols,
            "symbols_sha256": _symbols_sha256(symbols)}


def load_roster_file(path: str | Path, expected_date: str) -> list[str]:
    """Validate the Actions-side F10 roster date and digest before provider use."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        clean = validate_roster_payload(payload)
        expected = date.fromisoformat(str(expected_date)).isoformat()
    except RosterPublishError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        raise RosterPublishError("roster_file_invalid") from None
    if clean["data_date"] != expected:
        raise RosterPublishError("roster_data_date_mismatch")
    return clean["symbols"]


def validate_roster_payload(payload: object) -> dict:
    if not isinstance(payload, dict) or set(payload) != {"data_date", "symbols", "symbols_sha256"}:
        raise RosterPublishError("roster_payload_fields_invalid")
    try:
        day = date.fromisoformat(str(payload["data_date"])).isoformat()
    except (TypeError, ValueError):
        raise RosterPublishError("roster_data_date_invalid") from None
    symbols = payload["symbols"]
    if (not isinstance(symbols, list) or not symbols or len(symbols) > MAX_SYMBOLS or
            any(not isinstance(s, str) or not s.isdigit() for s in symbols) or
            symbols != sorted(symbols) or len(symbols) != len(set(symbols))):
        raise RosterPublishError("roster_symbols_invalid")
    digest = _symbols_sha256(symbols)
    if payload["symbols_sha256"] != digest:
        raise RosterPublishError("roster_hash_mismatch")
    return {"data_date": day, "symbols": symbols, "symbols_sha256": digest}


def _read_bounded(response) -> bytes:
    data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise RosterPublishError("github_response_too_large")
    return data


def _request_json(method: str, url: str, token: str, body: dict | None = None,
                  opener=None) -> tuple[int, dict | None]:
    raw = (json.dumps(body, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False).encode("utf-8") if body is not None else None)
    req = Request(url, data=raw, method=method, headers={
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json", "User-Agent": "stock-alert-f10-roster-sync/1",
    })
    call = opener or urlopen
    try:
        with call(req, timeout=TIMEOUT_SECONDS) as response:
            status = int(response.status)
            data = _read_bounded(response)
    except HTTPError as exc:
        # A 404 is the normal first-publication case; all other body details
        # are intentionally discarded to prevent credential or path leakage.
        if exc.code == 404 and method == "GET":
            return 404, None
        raise RosterPublishError(f"github_http_{int(exc.code)}") from None
    except (TimeoutError, URLError, OSError):
        raise RosterPublishError("github_transport_failed") from None
    try:
        parsed = json.loads(data.decode("utf-8")) if data else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RosterPublishError("github_response_invalid") from None
    if status < 200 or status >= 300:
        raise RosterPublishError(f"github_http_{status}")
    return status, parsed


def publish_roster(payload: dict, token: str, *, opener=None) -> dict:
    """Create/update one file in the pinned private repo; token never logged."""
    clean = validate_roster_payload(payload)
    if not isinstance(token, str) or not token.strip():
        raise RosterPublishError("github_token_missing")
    if "\n" in token or "\r" in token:
        raise RosterPublishError("github_token_invalid")
    encoded_path = quote(ROSTER_PATH, safe="/")
    endpoint = f"{API}/repos/{REPOSITORY}/contents/{encoded_path}"
    get_url = endpoint + "?ref=" + quote(BRANCH, safe="")
    status, current = _request_json("GET", get_url, token, opener=opener)
    current_sha = None
    if status == 200:
        if not isinstance(current, dict) or not isinstance(current.get("content"), str):
            raise RosterPublishError("existing_roster_file_invalid")
        try:
            current_payload = json.loads(base64.b64decode(current["content"], validate=False))
            current_clean = validate_roster_payload(current_payload)
            current_sha = str(current.get("sha") or "") or None
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
            raise RosterPublishError("existing_roster_file_invalid") from None
        if not current_sha:
            raise RosterPublishError("existing_roster_sha_missing")
        if current_clean["data_date"] > clean["data_date"]:
            raise RosterPublishError("older_roster_would_overwrite_newer")
        if current_clean == clean:
            return {"status": "UNCHANGED", "data_date": clean["data_date"],
                    "symbol_count": len(clean["symbols"]),
                    "symbols_sha256": clean["symbols_sha256"]}
    content = json.dumps(clean, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")) + "\n"
    put_body = {"message": f"Sync F10 symbol roster {clean['data_date']}",
                "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                "branch": BRANCH}
    if current_sha:
        put_body["sha"] = current_sha
    _request_json("PUT", endpoint, token, put_body, opener=opener)
    return {"status": "PUBLISHED", "data_date": clean["data_date"],
            "symbol_count": len(clean["symbols"]),
            "symbols_sha256": clean["symbols_sha256"]}


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".pending", dir=str(path.parent))
    pending = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def publish_once_after_f10(db_path: str | Path, data_date: str, marker_path: str | Path,
                           token: str | None = None, *, opener=None) -> dict:
    """Bounded once-per-date optional hook; failures are returned, never raised."""
    marker = Path(marker_path)
    try:
        if marker.exists():
            state = json.loads(marker.read_text(encoding="utf-8"))
            if state.get("data_date") == data_date:
                return {"status": "ALREADY_ATTEMPTED"}
        _atomic_json(marker, {"data_date": data_date, "status": "attempted"})
        current = token if token is not None else os.environ.get("F10_ROSTER_GITHUB_TOKEN", "")
        payload = build_roster_payload(db_path, data_date)
        result = publish_roster(payload, current, opener=opener)
        _atomic_json(marker, {"data_date": data_date, "status": result["status"],
                              "symbols_sha256": result["symbols_sha256"]})
        return result
    except BaseException as exc:
        # Do not leak exception text, environment, DB path, or HTTP response.
        try:
            _atomic_json(marker, {"data_date": str(data_date), "status": "failed",
                                  "reason": type(exc).__name__})
        except BaseException:
            pass
        return {"status": "FAILED", "reason": type(exc).__name__}


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--data-date", required=True)
    parser.add_argument("--marker", required=True)
    args = parser.parse_args(argv)
    result = publish_once_after_f10(args.db, args.data_date, args.marker)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] in {"PUBLISHED", "UNCHANGED", "ALREADY_ATTEMPTED"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
