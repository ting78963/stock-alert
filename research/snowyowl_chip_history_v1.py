"""Persist provider-computed concentration history in private Actions storage.

Render receives only the projected current-day JSON result; this SQLite is
kept on the private GitHub data branch and is never sent to Render.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import os

from research.f10_roster_publish_v1 import validate_roster_payload
from research.snowyowl_chip_sync_v1 import (
    FIELDS, SCHEMA, ChipSyncError, project_provider_payload, validate_payload,
)


class ChipHistoryError(ValueError):
    pass


def _load_symbols(path: str | Path, expected_date: str) -> list[str]:
    try:
        roster = validate_roster_payload(json.loads(Path(path).read_text(encoding="utf-8")))
        age = (date.fromisoformat(expected_date) - date.fromisoformat(roster["data_date"])).days
        if age < 0 or age > 7:
            raise ValueError
        return roster["symbols"]
    except Exception:
        raise ChipHistoryError("f10_roster_invalid_or_stale") from None


def persist_and_project(history_db: str | Path, provider_payload: dict,
                        expected_date: str, symbols: list[str]) -> dict:
    try:
        projected, coverage = project_provider_payload(provider_payload, expected_date, symbols)
        _, rows = validate_payload(projected, expected_date, symbols)
    except ChipSyncError:
        raise ChipHistoryError("provider_snapshot_invalid") from None
    path = Path(history_db)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with closing(sqlite3.connect(str(path), timeout=10, isolation_level=None)) as conn:
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS chip_concentration_history(
              stock_id TEXT NOT NULL,trade_date TEXT NOT NULL,
              concentration_1d REAL NULL,concentration_3d REAL NULL,concentration_5d REAL NULL,
              PRIMARY KEY(stock_id,trade_date))""")
            current_latest = conn.execute("SELECT MAX(trade_date) FROM chip_concentration_history").fetchone()[0]
            if current_latest and expected_date < current_latest:
                raise ChipHistoryError("refuse_stale_chip_history")
            conn.executemany("""INSERT INTO chip_concentration_history VALUES(?,?,?,?,?)
              ON CONFLICT(stock_id,trade_date) DO UPDATE SET
               concentration_1d=excluded.concentration_1d,
               concentration_3d=excluded.concentration_3d,
               concentration_5d=excluded.concentration_5d""", rows)
            conn.commit()
    except ChipHistoryError:
        raise
    except sqlite3.Error:
        raise ChipHistoryError("private_chip_history_write_failed") from None
    rows_json = projected["rows"]
    canonical = json.dumps(rows_json, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), allow_nan=False).encode("utf-8")
    result = {"schema": SCHEMA, "data_class": "PROVIDER_SNAPSHOT",
              "trade_date": expected_date, "source_symbol_count": len(rows_json),
              "f10_symbol_count": len(symbols),
              "f10_symbols_sha256": hashlib.sha256(
                  ("\n".join(sorted(symbols)) + "\n").encode("ascii")).hexdigest(),
              "rows_sha256": hashlib.sha256(canonical).hexdigest(), "rows": rows_json}
    return {"payload": result, "coverage": coverage, "rows_written": len(rows)}


def process_files(history_db: str | Path, provider_file: str | Path, roster_file: str | Path,
                   output_file: str | Path, expected_date: str) -> dict:
    try:
        provider = json.loads(Path(provider_file).read_text(encoding="utf-8"))
    except Exception:
        raise ChipHistoryError("provider_payload_unreadable") from None
    symbols = _load_symbols(roster_file, expected_date)
    result = persist_and_project(history_db, provider, expected_date, symbols)
    output = Path(output_file)
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=output.name + ".", suffix=".pending",
                                     dir=str(output.parent))
    os.close(fd)
    temp = Path(temporary)
    try:
        temp.write_text(json.dumps(result["payload"], ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":")), encoding="utf-8")
        os.replace(temp, output)
    finally:
        temp.unlink(missing_ok=True)
    return {"rows": result["rows_written"], "trade_date": expected_date,
            "payload_bytes": output.stat().st_size, "coverage": result["coverage"]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-db", required=True)
    parser.add_argument("--provider-file", required=True)
    parser.add_argument("--symbols-file", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--trade-date", required=True)
    args = parser.parse_args(argv)
    try:
        result = process_files(args.history_db, args.provider_file, args.symbols_file,
                               args.output, args.trade_date)
        counts = result["coverage"]
        print(f"CHIP_HISTORY_STATUS=PASS TRADE_DATE={result['trade_date']} "
              f"ROWS={result['rows']} PAYLOAD_BYTES={result['payload_bytes']} "
              f"VALID_1D={counts['valid']['concentration_1d']} "
              f"VALID_3D={counts['valid']['concentration_3d']} "
              f"VALID_5D={counts['valid']['concentration_5d']}")
        return 0
    except Exception as exc:
        reason = exc.args[0] if isinstance(exc, ChipHistoryError) and exc.args else type(exc).__name__
        print(f"CHIP_HISTORY_STATUS=FAIL REASON={reason}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
