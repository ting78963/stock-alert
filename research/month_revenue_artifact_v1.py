"""Bounded private GitHub Artifact transport for monthly-revenue snapshots."""
from __future__ import annotations

from datetime import date
import hashlib
import json
from pathlib import Path, PurePosixPath
import tempfile
from contextlib import closing
from zipfile import BadZipFile, ZipFile
from io import BytesIO

from research.month_revenue_daily_v1 import (
    ARCHIVE_DB_MEMBER, ARCHIVE_MANIFEST_MEMBER, MAX_REVENUE_DB_BYTES,
    MonthRevenueError, _db_hash, merge_snapshot_db,
)
from research.snowyowl_chip_artifact_transport_v1 import (
    API, ArtifactTransportError, _open_request, _read_limited, latest_artifact_id,
)

MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024


class RevenueArtifactError(ValueError):
    """Sanitized artifact validation or transfer failure."""


def download_archive(repo: str, artifact_id: int, token: str, *, timeout: float = 30,
                     opener=None) -> bytes:
    if not repo or "/" not in repo or not token or int(artifact_id) <= 0:
        raise RevenueArtifactError("artifact_configuration_invalid")
    try:
        with _open_request(f"{API}/repos/{repo}/actions/artifacts/{int(artifact_id)}/zip",
                           token, timeout, opener) as response:
            return _read_limited(response, MAX_ARCHIVE_BYTES)
    except ArtifactTransportError as exc:
        raise RevenueArtifactError("github_artifact_download_failed") from None


def _extract(raw: bytes, directory: Path) -> tuple[Path, dict]:
    try:
        with ZipFile(BytesIO(raw), "r") as archive:
            files = [item for item in archive.infolist() if not item.is_dir()]
            if {item.filename for item in files} != {ARCHIVE_DB_MEMBER, ARCHIVE_MANIFEST_MEMBER} or len(files) != 2:
                raise RevenueArtifactError("artifact_member_set_invalid")
            for item in files:
                name = PurePosixPath(item.filename)
                if name.is_absolute() or ".." in name.parts or item.file_size > MAX_REVENUE_DB_BYTES:
                    raise RevenueArtifactError("artifact_member_invalid")
                if item.compress_size and item.file_size / item.compress_size > 100:
                    raise RevenueArtifactError("artifact_compression_ratio_exceeded")
            manifest_raw = archive.read(ARCHIVE_MANIFEST_MEMBER)
            if len(manifest_raw) > MAX_MANIFEST_BYTES:
                raise RevenueArtifactError("artifact_manifest_too_large")
            manifest = json.loads(manifest_raw.decode("utf-8"))
            if not isinstance(manifest, dict):
                raise RevenueArtifactError("artifact_manifest_invalid")
            db_path = directory / ARCHIVE_DB_MEMBER
            with archive.open(ARCHIVE_DB_MEMBER) as source, db_path.open("wb") as target:
                total = 0
                while True:
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    total += len(block)
                    if total > MAX_REVENUE_DB_BYTES:
                        raise RevenueArtifactError("artifact_database_too_large")
                    target.write(block)
    except RevenueArtifactError:
        raise
    except (BadZipFile, OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, RuntimeError):
        raise RevenueArtifactError("artifact_archive_invalid") from None
    if manifest.get("database_sha256") != _db_hash(db_path):
        raise RevenueArtifactError("artifact_database_hash_mismatch")
    if manifest.get("schema") != "stock_month_revenue_snapshot_v1":
        raise RevenueArtifactError("artifact_schema_invalid")
    if manifest.get("data_class") not in {"PROVIDER_SNAPSHOT", "SYNTHETIC_ONLY"}:
        raise RevenueArtifactError("artifact_data_class_invalid")
    if (manifest.get("data_class") == "PROVIDER_SNAPSHOT"
            and manifest.get("source") not in {"FinMind", "MOPS_T21_OPEN_DATA"}):
        raise RevenueArtifactError("artifact_source_invalid")
    try:
        date.fromisoformat(str(manifest.get("as_of_date")))
        # This also validates the target period without exposing bad content.
        from research.month_revenue_daily_v1 import month_index
        month_index(str(manifest.get("target_period")))
    except (TypeError, ValueError, MonthRevenueError):
        raise RevenueArtifactError("artifact_identity_invalid") from None
    return db_path, manifest


def pull_latest_and_merge(target_db: str | Path, f10_db: str | Path, repo: str,
                          artifact_name: str, token: str, expected_as_of_date: str,
                          *, branch: str | None = None, timeout: float = 30,
                          opener=None) -> dict:
    """Read live F10, fetch one private artifact, then atomically merge it."""
    from research.snowyowl_chip_sync_v1 import load_f10_symbols
    try:
        symbols = load_f10_symbols(f10_db)
        artifact_id = latest_artifact_id(repo, artifact_name, token, branch, timeout, opener)
        raw = download_archive(repo, artifact_id, token, timeout=timeout, opener=opener)
        with tempfile.TemporaryDirectory(prefix="month-revenue-artifact-") as temp:
            snapshot_db, manifest = _extract(raw, Path(temp))
            merged = merge_snapshot_db(target_db, snapshot_db, manifest, symbols,
                                       expected_as_of_date)
        return {**merged, "artifact_id": artifact_id,
                "observation": manifest.get("observation"),
                "archive_bytes": len(raw), "data_class": manifest["data_class"]}
    except RevenueArtifactError:
        raise
    except Exception:
        # Never expose credentials, upstream URLs, response bodies or DB paths.
        raise RevenueArtifactError("artifact_or_merge_failed") from None


def restore_latest_staging_db(destination: str | Path, repo: str, artifact_name: str,
                              token: str, *, branch: str | None = None,
                              timeout: float = 30, opener=None) -> dict:
    """Restore the previous private snapshot into an Actions-local staging DB.

    The destination is atomically replaced only after archive and SQLite checks.
    This is for the Actions producer; Render should use pull_latest_and_merge.
    """
    import sqlite3
    import tempfile
    import os
    try:
        artifact_id = latest_artifact_id(repo, artifact_name, token, branch, timeout, opener)
        raw = download_archive(repo, artifact_id, token, timeout=timeout, opener=opener)
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="month-revenue-restore-") as temp:
            source, manifest = _extract(raw, Path(temp))
            pending = target.with_suffix(target.suffix + ".pending")
            try:
                with closing(sqlite3.connect(str(source))) as src:
                    with closing(sqlite3.connect(str(pending))) as dst:
                        src.backup(dst)
                if _db_hash(pending) != manifest["database_sha256"]:
                    raise RevenueArtifactError("restored_database_hash_mismatch")
                os.replace(pending, target)
            finally:
                pending.unlink(missing_ok=True)
        return {"status": "PASS", "artifact_id": artifact_id,
                "data_class": manifest["data_class"],
                "target_period": manifest["target_period"],
                "database_bytes": target.stat().st_size}
    except RevenueArtifactError:
        raise
    except ArtifactTransportError as exc:
        code = exc.args[0] if exc.args else "artifact_restore_failed"
        if code == "no_usable_artifact_found":
            raise RevenueArtifactError("no_prior_artifact_found") from None
        raise RevenueArtifactError("previous_snapshot_restore_failed") from None
    except Exception:
        raise RevenueArtifactError("previous_snapshot_restore_failed") from None
