"""One local backup batch. No deletion, network or automatic upload."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import os
import shutil
import sqlite3
from contextlib import closing
import tempfile

from money_flow_backup_v1 import backup


def daily_backup(source, directory, *, budget_bytes=5 * 1024**3,
                 reserve_bytes=1024**3):
    source = Path(source).resolve(strict=True)
    directory = Path(directory).resolve(strict=True)
    if not source.is_file() or not directory.is_dir():
        raise ValueError("source and dedicated backup directory must exist")
    if budget_bytes <= 0 or reserve_bytes < 0:
        raise ValueError("invalid disk limits")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        estimate = (db.execute("PRAGMA page_count").fetchone()[0] *
                    db.execute("PRAGMA page_size").fetchone()[0])
    # Count all retained files, including incomplete staging directories.
    used = sum(p.stat().st_size for p in directory.rglob("*")
               if p.is_file() and not p.is_symlink())
    if used + estimate > budget_bytes or shutil.disk_usage(directory).free < reserve_bytes + estimate:
        raise RuntimeError("backup disk threshold reached; no data deleted")
    # A private staging directory is atomically renamed only after both files exist.
    staging = Path(tempfile.mkdtemp(prefix=".pending-", dir=directory))
    try:
        digest = backup(source, staging / "research.sqlite")
        size = (staging / "research.sqlite").stat().st_size
        if used + size + 100 > budget_bytes or shutil.disk_usage(directory).free < reserve_bytes:
            raise RuntimeError("snapshot exceeds disk threshold; no old backup deleted")
        manifest = staging / "SHA256"
        with manifest.open("x") as f:
            f.write(digest + "  research.sqlite\n")
            f.flush()
            os.fsync(f.fileno())
        # Directory fsync is a POSIX operation; Windows flushes the files.
        if os.name == "posix":
            fd = os.open(staging, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + staging.name[9:]
        target = directory / name
        staging.rename(target)
        # Directory fsync is a POSIX operation; Windows flushes the files.
        if os.name == "posix":
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return target
    finally:
        if staging.exists():
            shutil.rmtree(staging)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("directory")
    parser.add_argument("--budget-mib", type=int, default=5120)
    parser.add_argument("--reserve-mib", type=int, default=1024)
    args = parser.parse_args()
    print(daily_backup(args.source, args.directory,
                       budget_bytes=args.budget_mib * 1024**2,
                       reserve_bytes=args.reserve_mib * 1024**2))

