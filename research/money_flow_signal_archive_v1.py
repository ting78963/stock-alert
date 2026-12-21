"""Offline-only archive of emitted FLEX messages and deduplicated tracking intents.
No network, LINE sender, market-data call or production integration.
"""
from datetime import datetime, timezone
from hashlib import sha256
import json
import sqlite3
from zoneinfo import ZoneInfo

TPE = ZoneInfo("Asia/Taipei")
KINDS = {"signal", "eod", "research"}
SOURCES = {"P1", "A", "B", "C", "VCP", "F15", "AI", "RPT"}

def stamp(value):
    d = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(d, datetime) or d.tzinfo is None or d.utcoffset() is None:
        raise ValueError("timezone-aware timestamp required")
    return d.astimezone(timezone.utc).isoformat(timespec="microseconds")

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)

class Archive:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS events (
            event_id TEXT PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL,
            trade_day TEXT NOT NULL, symbol TEXT, signal_at TEXT NOT NULL,
            received_at TEXT NOT NULL, digest TEXT NOT NULL, flex_json TEXT NOT NULL
          );
          CREATE INDEX IF NOT EXISTS events_day ON events(trade_day, symbol, received_at);
          CREATE TABLE IF NOT EXISTS tracking (
            trade_day TEXT NOT NULL, symbol TEXT NOT NULL, first_event_id TEXT NOT NULL,
            created_at TEXT NOT NULL, PRIMARY KEY (trade_day,symbol)
          );
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(events)")}
        if "published_at" not in columns:
            self.db.execute("ALTER TABLE events ADD COLUMN published_at TEXT")
        if "context_json" not in columns:
            self.db.execute("ALTER TABLE events ADD COLUMN context_json TEXT")

    def close(self):
        self.db.close()

    def capture(self, *, event_id, source, kind, signal_at, flex, symbol=None,
                received_at=None, published_at=None, trade_day=None, context=None):
        # Caller must attest that this is an actual emitted message; this
        # module does not send it or reconstruct a missing historical card.
        if not isinstance(event_id, str) or not event_id.strip() or source not in SOURCES or kind not in KINDS:
            raise ValueError("invalid event identity")
        if kind in {"signal", "research"} and (not isinstance(symbol, str) or not symbol.strip()):
            raise ValueError("signal symbol required")
        if symbol is not None and (not isinstance(symbol, str) or not symbol.strip()):
            raise ValueError("invalid symbol")
        if not isinstance(flex, dict) or set(flex) != {"type","altText","contents"} or flex["type"] != "flex":
            raise ValueError("only FLEX message, never recipient/transport envelope")
        if not isinstance(flex["altText"], str) or not isinstance(flex["contents"], dict) or flex["contents"].get("type") not in {"bubble","carousel"}:
            raise ValueError("invalid FLEX message")
        event_time = stamp(signal_at)
        arrival = stamp(received_at if received_at is not None else datetime.now(timezone.utc))
        if arrival < event_time:
            raise ValueError("received before event")
        day = datetime.fromisoformat(event_time).astimezone(TPE).date().isoformat()
        if trade_day is not None:
            from datetime import date
            if date.fromisoformat(trade_day).isoformat() != trade_day or (kind == "signal" and trade_day != day):
                raise ValueError("invalid trading day")
            if trade_day > day:
                raise ValueError("future trading day")
            day = trade_day
        published = stamp(published_at) if published_at is not None else None
        if published is not None and not event_time <= published <= arrival:
            raise ValueError("invalid publication chronology")
        if context is not None and not isinstance(context, dict):
            raise ValueError("invalid context")
        context_json = canonical(context) if context is not None else None
        payload = canonical(flex)
        identity = [source,kind,day,symbol,event_time,payload]
        if published is not None or context_json is not None:
            identity.extend([published,context_json])
        digest = sha256(canonical(identity).encode()).hexdigest()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            prior = self.db.execute("SELECT digest FROM events WHERE event_id=?", (event_id,)).fetchone()
            if prior:
                if prior["digest"] != digest:
                    raise ValueError("immutable event identity conflict")
                self.db.commit()
                return False, False
            self.db.execute("INSERT INTO events (event_id,source,kind,trade_day,symbol,signal_at,received_at,digest,flex_json,published_at,context_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (event_id,source,kind,day,symbol,event_time,arrival,digest,payload,published,context_json))
            new_intent = False
            if kind == "signal" and source == "B":
                # VCP is archived without requesting money-flow collection.
                # A legacy VCP intent must not prevent a later B signal.
                self.db.execute("""DELETE FROM tracking WHERE trade_day=? AND symbol=?
                    AND first_event_id IN (SELECT event_id FROM events WHERE source='VCP')""",(day,symbol))
                cur = self.db.execute("INSERT OR IGNORE INTO tracking VALUES (?,?,?,?)",
                                      (day,symbol,event_id,arrival))
                new_intent = cur.rowcount == 1
            self.db.commit()
            return True, new_intent
        except BaseException:
            self.db.rollback()
            raise

    def events_as_of(self, trade_day, cutoff, *, symbol=None, include_eod=False):
        t = stamp(cutoff)
        sql = "SELECT * FROM events WHERE trade_day=? AND signal_at<=? AND received_at<=?"
        args = [trade_day,t,t]
        if symbol is not None:
            sql += " AND symbol=?"
            args.append(symbol)
        if not include_eod:
            sql += " AND kind='signal'"
        sql += " ORDER BY received_at,event_id"
        return [{**dict(row), "flex": json.loads(row["flex_json"]), "context": json.loads(row["context_json"]) if row["context_json"] is not None else None}
                for row in self.db.execute(sql,args)]

    def tracking_intents(self):
        return [dict(x) for x in self.db.execute(
            "SELECT t.* FROM tracking t JOIN events e ON e.event_id=t.first_event_id WHERE e.source='B' ORDER BY t.created_at,t.trade_day,t.symbol")]
