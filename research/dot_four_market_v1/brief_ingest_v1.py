"""Import an authenticated, locally staged observer archive read-only.

The staging channel must be verified separately. Receipt on this machine is
the earliest time the forward engine may use the brief. No LINE requests.
"""
import json
import os
import sqlite3
from pathlib import Path

from engine import at, canon, digest, ts
from evidence_archive_v1 import Archive
from governance_v1 import require, utcnow


def ingest(source_path, archive, clock=utcnow):
    source = sqlite3.connect(Path(source_path).resolve().as_uri() + "?mode=ro", uri=True)
    source.execute("PRAGMA query_only=ON")
    count = 0
    try:
        for raw, in source.execute("SELECT payload FROM evidence WHERE kind='brief' ORDER BY rowid"):
            brief = json.loads(raw)
            card = brief["payload"]["flex"]
            card_hash = digest(card)
            key = "brief-transport:" + brief["day"] + ":" + card_hash
            row = source.execute("SELECT payload FROM evidence WHERE id=? AND kind='brief_transport'",
                                 (key,)).fetchone()
            require(row, "accepted transport missing")
            transport = json.loads(row[0])
            received = ts(clock())
            require(transport["card"] == card and transport["version"] == brief["version"]
                    and transport["source_ref"] == brief["source_ref"]
                    and digest(transport["messages"]) == transport["messages_sha256"]
                    and digest(brief["payload"]) == brief["sha256"], "brief integrity")
            require(ts(brief["generated_at"]) <= ts(brief["published_at"])
                    == ts(transport["accepted_at"]) <= ts(brief["available_at"]) <= received,
                    "brief clocks")
            ident = "brief:" + brief["day"] + ":" + brief["version"]
            source_sha = digest(brief)
            old = archive.db.execute("SELECT payload FROM evidence WHERE id=?", (ident,)).fetchone()
            if old:
                require(json.loads(old[0]).get("source_envelope_sha256") == source_sha,
                        "brief revision conflict")
                continue
            local = dict(brief, source_available_at=brief["available_at"], available_at=received,
                         source_envelope_sha256=source_sha,
                         transport_sha256=digest(transport))
            count += int(archive.append(ident, "brief", local))
    finally:
        source.close()
    return count


def publish_briefs(archive, directory):
    """Keep existing days; only export locally received pre-open briefs."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "briefs.json"
    existing = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
    for day, brief in archive.export()["briefs"].items():
        require(ts(brief["available_at"]) < at(day, "09:00:00"), "late brief")
        old = existing.get(day)
        if old is None or ts(old["available_at"]) < ts(brief["available_at"]):
            existing[day] = brief
    temp = path.with_suffix(".tmp")
    temp.write_text(canon(existing), encoding="utf8")
    os.replace(temp, path)
    return len(existing)
