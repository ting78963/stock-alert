"""Receive authenticated cloud inbox rows into a separate append-only research store.

ACK means durable receipt only. Messages never modify a trade or strategy.
"""
import json
import sqlite3
import urllib.parse
from pathlib import Path
from uuid import UUID

from contract_v1 import Store, envelope
from engine import canon, digest, ts
from governance_v1 import require, utcnow


def receive(root, transport, clock=utcnow):
    root = Path(root)
    db = sqlite3.connect(root / "hamilton-received-v1.sqlite3")
    out = Store(root / "dashboard-outbox-v1.sqlite3", "PUBLISHER", clock)
    try:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS received (
          id TEXT PRIMARY KEY, sha TEXT NOT NULL, received_at TEXT NOT NULL, body TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS received_u BEFORE UPDATE ON received BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS received_d BEFORE DELETE ON received BEGIN SELECT RAISE(ABORT,'append only'); END;
        """)
        offset = 0
        count = 0
        while True:
            query = urllib.parse.urlencode(dict(
                select="id,submitted_by,message,available_at,source_ref",
                order="id.asc", limit=500, offset=offset))
            url = transport.url.rsplit("/", 1)[0] + "/dot_hamilton_inbox_v1?" + query
            rows = json.loads(transport.request(url))
            require(isinstance(rows, list), "inbox response")
            for row in rows:
                ident = str(UUID(row["id"]))
                UUID(row["submitted_by"])
                require(isinstance(row["message"], str) and 0 < len(row["message"]) <= 10000,
                        "inbox message")
                require(row["source_ref"] and ts(row["available_at"]) <= clock(), "inbox time")
                sha = digest(row)
                old = db.execute("SELECT sha,received_at FROM received WHERE id=?", (ident,)).fetchone()
                if old:
                    require(old[0] == sha, "inbox immutable conflict")
                    received_at = old[1]
                else:
                    received_at = clock()
                    db.execute("INSERT INTO received VALUES (?,?,?,?)",
                               (ident, sha, received_at, canon(row)))
                    db.commit()
                    count += 1
                # Keep acknowledgement in BRIEF scope. Do not distribute message
                # content to accounts or interpret it as a trading instruction.
                source = "hamilton-receipt:" + ident
                rev = digest([ident, sha, received_at])
                e = envelope(timeline="FORWARD", account="A2", kind="discussion",
                             source_id=source, revision=rev, occurred_at=received_at,
                             available_at=received_at, scope="BRIEF", clock=clock,
                             payload=dict(kind="HAMILTON_ACK_V1", inbox_id=ident,
                                          received_at=received_at, status="RECEIVED"))
                out.append(e)
            offset += len(rows)
            if len(rows) < 500:
                break
        return count
    finally:
        out.close()
        db.close()
