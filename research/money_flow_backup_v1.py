"""Local, consistent SQLite snapshots for money-flow research; no network.

Run outside the production worker. A successful snapshot is not an offsite backup.
Use a fresh destination on a local filesystem that supports atomic hard links.
"""
import argparse
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from contextlib import closing


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")


def _snapshot(source, destination, deadline_seconds=60, expected_sha256=None):
    source = Path(source).resolve(strict=True)
    destination = Path(destination).absolute()
    if not source.is_file() or source.stat().st_size == 0:
        raise ValueError("source must be an existing nonempty database")
    if source == destination.resolve() or destination.exists():
        raise FileExistsError(destination)
    if not 1 <= deadline_seconds <= 600:
        raise ValueError("deadline must be between 1 and 600 seconds")
    if expected_sha256 is not None and sha256_file(source) != expected_sha256:
        raise ValueError("backup checksum mismatch")
    if not destination.parent.is_dir():
        raise ValueError("destination directory must already exist")
    fd, name = tempfile.mkstemp(prefix=".money-flow-", suffix=".tmp",
                                dir=destination.parent)
    os.close(fd)
    temp = Path(name)
    deadline = time.monotonic() + deadline_seconds

    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError("SQLite snapshot exceeded deadline")

    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro",
                                     uri=True, timeout=2)) as src:
            with closing(sqlite3.connect(temp, timeout=2)) as dst:
                src.backup(dst, pages=128, progress=progress, sleep=0.05)
                dst.execute("PRAGMA journal_mode=DELETE")
                _check(dst)
        digest = sha256_file(temp)
        if expected_sha256 is not None and sha256_file(source) != expected_sha256:
            raise ValueError("backup changed during restore")
        with temp.open("r+b") as handle:
            os.fsync(handle.fileno())
        # Atomic publication, never overwrite an existing snapshot or live DB.
        os.link(temp, destination)
        if os.name == "posix":
            dirfd = os.open(destination.parent, os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        return digest
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(temp) + suffix).unlink(missing_ok=True)


def backup(source, destination, deadline_seconds=60):
    return _snapshot(source, destination, deadline_seconds)


def restore(snapshot, destination, expected_sha256, deadline_seconds=60):
    """Restore ONLY into a new path. Never replace the active research database."""
    if (len(expected_sha256) != 64
            or any(c not in "0123456789abcdef" for c in expected_sha256)):
        raise ValueError("expected lowercase SHA-256 digest")
    # A published backup uses DELETE mode. Refuse unrelated sidecars.
    if any(Path(str(snapshot) + s).exists() for s in ("-wal", "-shm", "-journal")):
        raise ValueError("backup must be a standalone database file")
    return _snapshot(snapshot, destination, deadline_seconds, expected_sha256)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("destination")
    parser.add_argument("--restore-sha256")
    args = parser.parse_args()
    if args.restore_sha256:
        digest = restore(args.source, args.destination, args.restore_sha256)
    else:
        digest = backup(args.source, args.destination)
    print("SHA256", digest)
    print("LOCAL_SNAPSHOT_OK")


if __name__ == "__main__":
    main()

