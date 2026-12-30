"""Recover only a verified Worker-health latch; never clear other stops."""
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

RECOVERABLE = frozenset(("worker_error_log", "worker_instance_unhealthy",
                         "receipt_evidence_invalid"))


def legacy_reason(root, stop):
    """Match an old generic latch to its contemporaneous health audit."""
    from datetime import timedelta
    at = datetime.fromisoformat(stop["at"])
    day = at.astimezone(timezone(timedelta(hours=8))).date().isoformat()
    path = Path(root) / "days" / day.replace("-", "") / ("usage-" + day + ".jsonl")
    if not path.is_file():
        return None
    matches = []
    with path.open(encoding="utf8") as f:
        for line in f:
            try:
                row = json.loads(line)
                if (row.get("event") == "worker_health_failure" and row.get("hard") is True
                        and abs((datetime.fromisoformat(row["at"]) - at).total_seconds()) <= 5):
                    matches.append(row.get("reason"))
            except (ValueError, KeyError, TypeError):
                continue
    return matches[0] if len(matches) == 1 else None


def append_event(root, event, **details):
    row = dict(at=datetime.now(timezone.utc).isoformat(), event=event, **details)
    data = (json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode("utf8")
    fd = os.open(str(Path(root) / "health-stop-recovery.jsonl"),
                 os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def recover(root, *, health, guard, emit=append_event, sleep=time.sleep):
    """Wait without market requests. False means a non-health latch needs review."""
    root = Path(root)
    path = root / "emergency.stop"
    raw = path.read_bytes()
    stop = json.loads(raw)
    if stop.get("reason") != "worker_health_unsafe":
        return False
    reason = stop.get("health_reason") or legacy_reason(root, stop)
    if reason not in RECOVERABLE:
        return False
    sha = hashlib.sha256(raw).hexdigest()
    emit(root, "health_stop_wait", reason=reason, stop_sha256=sha)
    successes = 0
    while True:
        guard()
        if not path.exists() or path.read_bytes() != raw:
            return False
        try:
            evidence = health()
            if (not isinstance(evidence, dict) or evidence.get("instance_count", 0) < 1
                    or evidence.get("error_matches") != 0
                    or not 0 <= evidence.get("metric_age_seconds", -1) <= 120):
                raise ValueError("health_evidence_incomplete")
        except Exception as exc:
            successes = 0
            emit(root, "health_check_failed", reason=getattr(exc, "reason", type(exc).__name__),
                 stop_sha256=sha)
        else:
            successes += 1
            emit(root, "health_check_passed", consecutive=successes, evidence=evidence, stop_sha256=sha)
            if successes == 3:
                guard()
                if not path.exists() or path.read_bytes() != raw:
                    return False
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                archive = root / ("emergency.stop.archived-" + stamp)
                emit(root, "health_stop_release_authorized", archive=archive.name, stop_sha256=sha)
                path.rename(archive)
                emit(root, "health_stop_recovered", archive=archive.name, stop_sha256=sha)
                return True
        sleep(30)
