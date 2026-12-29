"""Prospective two-account adapter. Original sealed engine and ledgers stay intact."""
import argparse
import hashlib
import json
import sqlite3
import time
from pathlib import Path
import forward
from policy_close_v2 import CloseMarket
from engine import canon, digest, at, ts
from governance_v1 import require

ACTIVE = ("A2", "B2")


def adapter_hash():
    return hashlib.sha256(Path(__file__).read_text(encoding="utf-8-sig").encode()).hexdigest()


def archive_fingerprint(ledger):
    db = sqlite3.connect(Path(ledger).resolve().as_uri() + "?mode=ro", uri=True)
    db.execute("PRAGMA query_only=ON")
    try:
        result = {}
        for table in ("paper_accounts", "paper_decisions", "paper_results", "dot_marks",
                      "dot_versions", "dot_journal", "dot_discussion"):
            rows = db.execute(f"SELECT * FROM {table} WHERE account IN ('A1','B1') ORDER BY rowid").fetchall()
            result[table] = dict(count=len(rows), sha256=digest(rows))
        return result
    finally:
        db.close()


def seal(path, ledger, day):
    now = forward.now_stamp()
    require(now < at(day, "09:00:00"), "seal before market open")
    body = dict(policy="dot-two-account-v1", active=list(ACTIVE), effective_day=day,
                created_at=now, adapter_sha256=adapter_hash(), retired=archive_fingerprint(ledger))
    with Path(path).open("x", encoding="utf8") as f:
        json.dump(dict(body=body, sha256=digest(body)), f, ensure_ascii=False, indent=2)


def verify_seal(path):
    doc = json.loads(Path(path).read_text(encoding="utf8"))
    body = doc["body"]
    require(doc["sha256"] == digest(body) and body["adapter_sha256"] == adapter_hash()
            and body["active"] == list(ACTIVE) and ts(body["created_at"]) < at(body["effective_day"], "09:00:00"),
            "two-account seal mismatch")
    return body


class ActiveMarket(CloseMarket):
    @classmethod
    def resume(cls, path):
        market = super().resume(path)
        # The old account tables remain available for read-only audit.
        # Checkpoints iterate ledgers, so exclude retired accounts there too.
        market.ledgers = {a: market.ledgers[a] for a in ACTIVE}
        return market


def tick(ledger, surface, inputs, clock=None):
    # The original sealed source is unchanged. Only this process uses the adapter.
    previous_accounts, previous_market = forward.ACCOUNTS, forward.CloseMarket
    forward.ACCOUNTS, forward.CloseMarket = ACTIVE, ActiveMarket
    try:
        return forward.tick(ledger, surface, inputs, clock)
    finally:
        forward.ACCOUNTS, forward.CloseMarket = previous_accounts, previous_market


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("ledger", "surface-db", "inputs", "heartbeat", "manifest"):
        p.add_argument("--" + name, required=True)
    p.add_argument("--seal-day")
    p.add_argument("--watch", action="store_true")
    a = p.parse_args()
    if a.seal_day:
        seal(a.manifest, a.ledger, a.seal_day)
        return
    policy = verify_seal(a.manifest)
    while True:
        try:
            require(forward.now_stamp() >= policy["created_at"], "clock before seal")
            result = tick(a.ledger, a.surface_db, a.inputs)
        except Exception as exc:
            if not a.watch:
                raise
            result = "ERROR_" + type(exc).__name__
        target = Path(a.heartbeat)
        temp = target.with_suffix(".tmp")
        temp.write_text(canon(dict(at=forward.now_stamp(), status=result,
                                   active_accounts=list(ACTIVE))), encoding="utf8")
        temp.replace(target)
        if not a.watch:
            print(result)
            break
        time.sleep(30)


if __name__ == "__main__":
    main()
