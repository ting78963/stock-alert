"""Capture already available local market snapshots without fetching prices.

The capture clock is the earliest availability this adapter can attest to.
It never assigns that time to the historical market event itself.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path

from engine import at, cents, digest, ts
from evidence_archive_v1 import Archive
from governance_v1 import require, utcnow


def export_inputs(archive, directory):
    """Publish only archived evidence; never write the separate execution proofs."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    data = archive.export()
    for key, name in (("bars", "bars.json"), ("index", "index.json"), ("briefs", "briefs.json")):
        path = directory / name
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(data[key], ensure_ascii=False), encoding="utf-8")
        os.replace(temp, path)


def capture(archive, path, kind, source_ref, clock=utcnow):
    require(kind in ("bar", "index") and source_ref, "source required")
    raw = Path(path).read_bytes()
    rows = json.loads(raw.decode("utf-8-sig"))
    require(isinstance(rows, list), "source rows")
    file_hash = hashlib.sha256(raw).hexdigest()
    now = clock()
    count = 0
    for row in rows:
        day = row.get("day") or row.get("date")
        require(day and at(day, "13:30:00") <= now, "unfinished day")
        require(kind == "index" or row.get("symbol"), "symbol required")
        cents(row["close"])
        if kind == "bar":
            for field in ("open", "high", "low"):
                cents(row[field])
        # Row content, not capture time, identifies a source revision.
        market = {k: v for k, v in row.items() if k not in ("available_at", "version", "source_ref")}
        version = digest([source_ref, market])
        key = ":".join((kind, day, row.get("symbol", "INDEX"), version))
        if archive.db.execute("SELECT 1 FROM evidence WHERE id=?", (key,)).fetchone():
            continue
        record = dict(market, day=day, source_ref=source_ref, version=version,
                      source_file_sha256=file_hash, available_at=now)
        if row.get("available_at"):
            require(ts(row["available_at"]) <= now, "future source time")
            record["source_available_at"] = ts(row["available_at"])
        count += int(archive.bar(kind=kind, record=record))
    return count


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--archive", required=True)
    p.add_argument("--source", required=True)
    p.add_argument("--source-ref", required=True)
    p.add_argument("--kind", choices=("bar", "index"), required=True)
    a = p.parse_args()
    archive = Archive(a.archive)
    try:
        print("captured", capture(archive, a.source, a.kind, a.source_ref))
    finally:
        archive.close()
