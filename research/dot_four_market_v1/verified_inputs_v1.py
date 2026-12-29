"""Import source-verified local snapshots with their actual verification time.

The verification manifest and SSH snapshots are private Surface artifacts.
No network calls are made here. Historical source availability remains unknown.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path

from engine import at, cents, canon, digest, ts
from evidence_archive_v1 import Archive
from execution_evidence_v1 import execution_evidence
from governance_v1 import require, utcnow


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical_sha(value):
    return sha(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode())


def records(kind, rows, source, observed, file_sha, now):
    observed = ts(observed)
    require(source and file_sha and observed <= ts(now), "unverified source time")
    for raw in rows:
        day = raw.get("day") or raw.get("date")
        require(day and at(day, "13:30:00") <= observed, "unfinished daily bar")
        cents(raw["close"])
        if kind == "bar":
            require(raw.get("symbol"), "missing symbol")
            o, h, l, c = [cents(raw[k]) for k in ("open", "high", "low", "close")]
            require(l <= min(o, c) <= max(o, c) <= h, "invalid OHLC")
        market = {k: v for k, v in raw.items() if k not in ("date", "day")}
        market["day"] = day
        version = digest([source, market])
        yield dict(market, source_ref=source, version=version, available_at=observed,
                   source_file_sha256=file_sha, source_time_status="UNKNOWN",
                   availability_basis="LOCAL_SOURCE_VERIFICATION")


def ingest(archive, batches, now=None):
    now = now or utcnow()
    prepared = []
    for kind, rows, source, observed, file_sha in batches:
        require(kind in ("bar", "index"), "unsupported source")
        for r in records(kind, rows, source, observed, file_sha, now):
            key = ":".join((kind, r["day"], r.get("symbol", "INDEX"), r["version"]))
            prepared.append((key, kind, r))
    db = archive.db
    db.execute("BEGIN IMMEDIATE")
    count = 0
    try:
        for key, kind, r in prepared:
            old = db.execute("SELECT payload FROM evidence WHERE id=?", (key,)).fetchone()
            if old:
                # A later verification must never replace the first availability.
                prior = json.loads(old[0])
                require(prior["version"] == r["version"] and prior["source_ref"] == r["source_ref"],
                        "source conflict")
                continue
            db.execute("INSERT INTO evidence VALUES (?,?,?,?,?)",
                       (key, kind, r["available_at"], digest(r), canon(r)))
            count += 1
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return count


def load_batches(manifest, snapshots):
    batches = []
    for item in json.loads(Path(manifest).read_text(encoding="utf8")):
        raw = Path(item["path"]).read_bytes()
        require(sha(raw) == item["file_sha256"], "local file changed")
        rows = json.loads(raw.decode("utf-8-sig"))
        ordered = sorted(rows, key=lambda r: (r.get("symbol", ""), r.get("day", r.get("date"))))
        require(len(ordered) == item["rows"] and canonical_sha(ordered) == item["source_sha256"],
                "source verification mismatch")
        batches.append((item["kind"], ordered, item["source_ref"], item["verified_at"], item["file_sha256"]))
    for path in snapshots:
        raw = Path(path).read_bytes()
        doc = json.loads(raw)
        require(doc["schema"] == "dot.render-market-snapshot.v1"
                and canonical_sha(doc["data"]) == doc["sha256"], "snapshot hash mismatch")
        for key, kind in (("bars", "bar"), ("index", "index")):
            batches.append((kind, doc["data"][key], doc["sources"][key], doc["observed_at"], sha(raw)))
    return batches


def publish(archive, directory):
    """Only replace the two market inputs; leave briefs and proofs untouched."""
    data = archive.export()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    proofs = [json.loads(raw) for (raw,) in archive.db.execute(
        "SELECT payload FROM evidence WHERE kind='proof' ORDER BY id")]
    if proofs:
        data["proofs"] = proofs
    keys = ("bars", "index", "proofs") if proofs else ("bars", "index")
    for key in keys:
        dest = directory / (key + ".json")
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps(data[key], ensure_ascii=False), encoding="utf8")
        os.replace(tmp, dest)
    return {key: len(data[key]) for key in keys}


def capture_execution(archive, manifest, now=None):
    """Import only an explicitly reviewed source artifact, never a trade print."""
    now = now or utcnow()
    doc = json.loads(Path(manifest).read_text(encoding="utf8"))
    require(doc.get("review_ref") and doc.get("source_ref"), "source review required")
    raw = Path(doc["path"]).read_bytes()
    require(sha(raw) == doc["sha256"], "execution artifact changed")
    observed = ts(doc["observed_at"])
    require(observed <= ts(now), "future observation")
    rows = json.loads(raw.decode("utf-8-sig"))
    validated = []
    for row in rows:
        require(row.get("source_ref") == doc["source_ref"], "execution source mismatch")
        proof = execution_evidence(row, observed, now)
        proof.update(source_file_sha256=doc["sha256"], review_ref=doc["review_ref"])
        validated.append(proof)
    added = 0
    for proof in validated:
        key = "proof:" + digest([proof["source_ref"], proof["source_record_id"]])
        old = archive.db.execute("SELECT payload FROM evidence WHERE id=?", (key,)).fetchone()
        if old:
            prior = json.loads(old[0])
            require(prior["source_file_sha256"] == proof["source_file_sha256"], "execution conflict")
            continue
        added += int(archive.append(key, "proof", proof))
    return added


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", required=True)
    p.add_argument("--snapshot", action="append", default=[])
    p.add_argument("--execution-manifest", help="reviewed executable evidence artifact only")
    p.add_argument("--archive", required=True)
    p.add_argument("--output", required=True)
    a = p.parse_args()
    archive = Archive(a.archive)
    try:
        n = ingest(archive, load_batches(a.manifest, a.snapshot))
        if a.execution_manifest:
            capture_execution(archive, a.execution_manifest)
        print(canon(dict(added=n, published=publish(archive, a.output))))
    finally:
        archive.close()
