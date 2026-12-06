"""Actions-only MOPS updater that publishes a latest-only result artifact.

The supplied SQLite file is the durable private-repository history checkout.
It is updated in place by existing MOPS logic; only the compact calculated
latest result package is intended for Render.
"""
from __future__ import annotations

import argparse
from datetime import date
import json
import os
from pathlib import Path
import re
import tempfile

from research.f10_roster_publish_v1 import validate_roster_payload
from research.latest_market_data_v1 import LatestDataError, build_revenue_latest, encode_revenue_latest
from research.mops_month_revenue_v1 import MopsRevenueError, update_from_open_data


_SAFE_SOURCE_REASON = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _safe_source_diagnostics(summary: dict) -> dict:
    """Expose per-feed status without URLs, response bodies, or exception text."""
    markets = summary.get("markets") if isinstance(summary, dict) else None
    markets = markets if isinstance(markets, dict) else {}
    result = {}
    for market in ("sii", "otc"):
        item = markets.get(market)
        if not isinstance(item, dict):
            result[market] = {"status": "UNKNOWN", "reason": "feed_status_unavailable"}
            continue
        status = item.get("status")
        status = status if status in {"PASS", "FAIL"} else "UNKNOWN"
        diagnostic = {"status": status}
        if status != "PASS":
            reason = item.get("reason")
            diagnostic["reason"] = (reason if isinstance(reason, str) and
                                    _SAFE_SOURCE_REASON.fullmatch(reason)
                                    else "source_failure")
        result[market] = diagnostic
    return result


def _roster(path: str | Path, as_of_date: str, max_age_days: int = 7) -> list[str]:
    try:
        item = validate_roster_payload(json.loads(Path(path).read_text(encoding="utf-8")))
        age = (date.fromisoformat(as_of_date) - date.fromisoformat(item["data_date"])).days
        if age < 0 or age > max_age_days:
            raise ValueError
        return item["symbols"]
    except Exception:
        raise MopsRevenueError("f10_roster_invalid_or_stale") from None


def produce(history_db: str | Path, roster_path: str | Path, output: str | Path,
            as_of_date: str, *, fetcher=None) -> dict:
    try:
        day = date.fromisoformat(as_of_date).isoformat()
    except (TypeError, ValueError):
        raise MopsRevenueError("invalid_as_of_date") from None
    symbols = _roster(roster_path, day)
    db = Path(history_db)
    if not db.is_file():
        raise MopsRevenueError("private_history_database_missing")
    summary = update_from_open_data(db, symbols, retrieved_on=day, fetcher=fetcher)
    if summary.get("status") != "PASS":
        raise MopsRevenueError(
            "official_feed_incomplete_no_result_published",
            source_diagnostics=_safe_source_diagnostics(summary),
        )
    try:
        payload = build_revenue_latest(db, symbols, day, history_start="2013-01")
        raw = encode_revenue_latest(payload)
    except LatestDataError as exc:
        raise MopsRevenueError(exc.args[0] if exc.args else "latest_result_invalid") from None
    target = Path(output)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, pending_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".pending",
                                        dir=str(target.parent))
    os.close(fd)
    pending = Path(pending_name)
    try:
        pending.write_bytes(raw)
        os.replace(pending, target)
    finally:
        pending.unlink(missing_ok=True)
    return {"status": "PASS", "data_updated_date": day,
            "f10_symbols": len(symbols), "rows": len(payload["rows"]),
            "payload_bytes": len(raw), "market_status": summary["markets"]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-db", required=True,
                        help="Private Git branch durable history SQLite; never upload this file to Render")
    parser.add_argument("--symbols-file", required=True)
    parser.add_argument("--result-output", required=True)
    parser.add_argument("--as-of-date", required=True)
    args = parser.parse_args(argv)
    try:
        result = produce(args.history_db, args.symbols_file, args.result_output,
                         args.as_of_date)
        print(json.dumps({k: v for k, v in result.items() if k != "market_status"}, sort_keys=True))
        for market, status in result["market_status"].items():
            print(f"MARKET={market} STATUS={status.get('status')} PERIOD={status.get('period')} "
                  f"F10_VALID={status.get('valid_count')} NEW={status.get('new_filing_count')} "
                  f"CORRECTED={status.get('current_correction_count', 0) + status.get('prior_correction_count', 0)}")
        return 0
    except Exception as exc:
        reason = exc.args[0] if isinstance(exc, MopsRevenueError) and exc.args else type(exc).__name__
        result = {"status": "STOPPED", "reason": reason}
        diagnostics = getattr(exc, "source_diagnostics", None)
        if isinstance(diagnostics, dict):
            result["sources"] = diagnostics
        print(json.dumps(result, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
