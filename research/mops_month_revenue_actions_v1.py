"""Actions-side MOPS current-feed producer for the existing private Artifact."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sqlite3

from research.f10_roster_publish_v1 import validate_roster_payload
from research.month_revenue_artifact_v1 import RevenueArtifactError, restore_latest_staging_db
from research.month_revenue_daily_v1 import create_snapshot_archive
from research.mops_month_revenue_v1 import MopsRevenueError, update_from_open_data
from research.month_revenue_pilot_v1 import _create_schema


def _load_roster(path: str | Path, as_of_date: str, max_age_days: int = 7) -> tuple[list[str], dict]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        clean = validate_roster_payload(payload)
        as_of = date.fromisoformat(as_of_date)
        roster_day = date.fromisoformat(clean["data_date"])
    except Exception:
        raise MopsRevenueError("f10_roster_invalid") from None
    age = (as_of - roster_day).days
    if age < 0 or age > max_age_days:
        raise MopsRevenueError("f10_roster_stale")
    return clean["symbols"], clean


def _filter_actions_staging_db(db_path: str | Path, symbols: list[str]) -> None:
    """Keep the artifact aligned to current F10; this only edits Actions staging."""
    with sqlite3.connect(str(db_path), timeout=20) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TEMP TABLE current_f10_symbols(symbol TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO current_f10_symbols(symbol) VALUES(?)",
                         [(sid,) for sid in symbols])
        conn.execute("DELETE FROM stock_month_revenue WHERE NOT EXISTS ("
                      "SELECT 1 FROM current_f10_symbols f WHERE f.symbol=stock_month_revenue.stock_id)")
        conn.commit()


def _latest_period(db_path: str | Path) -> str:
    with sqlite3.connect(str(db_path), timeout=10) as conn:
        row = conn.execute("SELECT MAX(revenue_year*12+revenue_month-1) "
                           "FROM stock_month_revenue").fetchone()
    if not row or row[0] is None:
        raise MopsRevenueError("revenue_snapshot_empty")
    return f"{int(row[0]) // 12:04d}-{int(row[0]) % 12 + 1:02d}"


def _staging_has_provider_history(db_path: Path) -> bool:
    if not db_path.is_file():
        return False
    try:
        with sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True,
                             timeout=3) as conn:
            table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                 "AND name='stock_month_revenue'").fetchone()
            if not table:
                return False
            count = conn.execute("SELECT COUNT(*) FROM stock_month_revenue").fetchone()[0]
            if not count:
                return False
            columns = {row[1] for row in conn.execute("PRAGMA table_info(stock_month_revenue)")}
            if "source" not in columns:
                return False
            sources = {str(row[0]) for row in conn.execute(
                "SELECT DISTINCT source FROM stock_month_revenue")}
            return bool(sources) and all(
                value == "FinMind" or value.startswith("MOPS_T21_")
                for value in sources)
    except sqlite3.Error:
        raise MopsRevenueError("staging_database_invalid") from None


def _staging_has_rows(db_path: Path) -> bool:
    if not db_path.is_file():
        return False
    try:
        with sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True,
                             timeout=3) as conn:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                  "AND name='stock_month_revenue'").fetchone()
            return bool(exists and conn.execute(
                "SELECT 1 FROM stock_month_revenue LIMIT 1").fetchone())
    except sqlite3.Error:
        raise MopsRevenueError("staging_database_invalid") from None


def produce(db_path: str | Path, roster_path: str | Path, artifact_path: str | Path,
            as_of_date: str, *, repo: str, prior_artifact: str, token: str,
            branch: str = "main", fetcher=None) -> dict:
    """Restore the prior private snapshot, update the two official feeds, export ZIP."""
    try:
        day = date.fromisoformat(as_of_date).isoformat()
    except (TypeError, ValueError):
        raise MopsRevenueError("invalid_as_of_date") from None
    symbols, roster = _load_roster(roster_path, day)
    db = Path(db_path)
    if not _staging_has_provider_history(db):
        if _staging_has_rows(db):
            raise MopsRevenueError("staging_snapshot_source_unverified")
        try:
            restored = restore_latest_staging_db(db, repo, prior_artifact, token, branch=branch,
                                                 timeout=30)
        except RevenueArtifactError as exc:
            if exc.args != ("no_prior_artifact_found",):
                raise MopsRevenueError("prior_provider_snapshot_required") from None
            # A genuinely absent snapshot may bootstrap only the current two
            # official feeds. This is not a substitute for the 2013 history
            # backfill; the manifest still records only the available period.
            db.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(db)) as conn:
                _create_schema(conn)
                conn.commit()
            restored = {"data_class": "PROVIDER_SNAPSHOT"}
        if restored.get("data_class") == "SYNTHETIC_ONLY":
            raise MopsRevenueError("synthetic_artifact_cannot_seed_provider_snapshot")
        if restored.get("data_class") != "PROVIDER_SNAPSHOT":
            raise MopsRevenueError("prior_provider_snapshot_required")

    if not db.is_file():
        raise MopsRevenueError("staging_database_missing")

    summary = update_from_open_data(db, symbols, retrieved_on=day, fetcher=fetcher)
    if summary["status"] == "FAIL":
        raise MopsRevenueError("both_market_feeds_failed")
    _filter_actions_staging_db(db, symbols)
    target_period = _latest_period(db)
    source_symbols = sorted({str(x) for x in symbols})
    updated_count = sum(
        int(market.get("new_filing_count", 0)) +
        int(market.get("current_correction_count", 0)) +
        int(market.get("prior_correction_count", 0))
        for market in summary["markets"].values() if market.get("status") == "PASS")
    update_summary = {
        "source": "MOPS_T21_OPEN_DATA",
        "updated_symbols": [],
        "pending_symbols": [],
        "failed_symbols": [],
        "failed_count": sum(1 for value in summary["markets"].values()
                            if value.get("status") == "FAIL"),
        "observation": summary,
        "f10_roster_date": roster["data_date"],
    }
    manifest = create_snapshot_archive(
        db, artifact_path, source_symbols, target_period=target_period,
        as_of_date=day, data_class="PROVIDER_SNAPSHOT", update_summary=update_summary,
        updated_count=updated_count,
    )
    return {"status": summary["status"], "manifest": manifest,
            "observation": summary, "artifact_bytes": Path(artifact_path).stat().st_size,
            "database_bytes": db.stat().st_size}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols-file", required=True)
    parser.add_argument("--db", required=True, help="Actions-local staging SQLite")
    parser.add_argument("--artifact-output", required=True)
    parser.add_argument("--as-of-date", required=True)
    parser.add_argument("--repo", default="ting78963/snowyowl-chip-probe-test")
    parser.add_argument("--prior-artifact", default="month-revenue-daily-v1")
    parser.add_argument("--branch", default="main")
    args = parser.parse_args(argv)
    import os
    try:
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if not token:
            raise MopsRevenueError("github_artifact_token_missing")
        result = produce(args.db, args.symbols_file, args.artifact_output,
                         args.as_of_date, repo=args.repo,
                         prior_artifact=args.prior_artifact, token=token,
                         branch=args.branch)
        print(json.dumps({"status": result["status"], "source": result["manifest"]["source"],
                          "periods": {m: v.get("period") for m, v in result["observation"]["markets"].items()},
                          "f10_count": result["manifest"]["f10_symbol_count"],
                          "archive_bytes": result["artifact_bytes"],
                          "database_bytes": result["database_bytes"]}, sort_keys=True))
        return 0 if result["status"] in {"PASS", "PARTIAL"} else 2
    except Exception as exc:
        code = exc.args[0] if isinstance(exc, MopsRevenueError) and exc.args else type(exc).__name__
        print(json.dumps({"status": "STOPPED", "stage": "mops_producer", "reason": code}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
