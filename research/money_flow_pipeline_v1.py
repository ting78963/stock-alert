"""Offline research handoff, FIFO checkpoints and paper ledger. No network or orders."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import re
import sqlite3
from zoneinfo import ZoneInfo

from money_flow_signal_archive_v1 import stamp, canonical

TPE = ZoneInfo("Asia/Taipei")


def instant(value):
    return datetime.fromisoformat(stamp(value))


def money(value, *, positive=False):
    try:
        n = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid decimal") from exc
    if not n.is_finite() or n < 0 or (positive and n == 0):
        raise ValueError("invalid nonnegative amount")
    return n


class Pipeline:
    """Same SQLite file as Archive; one intent per stock/day, FIFO by arrival."""
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS flow_jobs (
            day TEXT, symbol TEXT, event_id TEXT NOT NULL, available TEXT NOT NULL,
            state TEXT NOT NULL, lease_until TEXT, owner TEXT, cursor TEXT,
            PRIMARY KEY(day,symbol));
          CREATE TABLE IF NOT EXISTS paper_decisions (
            id TEXT PRIMARY KEY, event_id TEXT NOT NULL, decided TEXT NOT NULL,
            quote_at TEXT NOT NULL, known_at TEXT NOT NULL, action TEXT NOT NULL,
            price TEXT, quantity INTEGER NOT NULL, fee TEXT NOT NULL, reason TEXT NOT NULL,
            snapshot TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS paper_closes (
            entry_id TEXT PRIMARY KEY, exit_id TEXT UNIQUE NOT NULL,
            net TEXT NOT NULL, cost TEXT NOT NULL);
        """)

    def close(self):
        self.db.close()

    def enqueue(self, archive):
        # Archive owns the atomic event + tracking insertion. Reconciliation
        # can run repeatedly after a crash; no production calls are made here.
        rows = archive.tracking_intents()
        with self.db:
            for r in rows:
                self.db.execute("INSERT OR IGNORE INTO flow_jobs(day,symbol,event_id,available,state) VALUES (?,?,?,?, 'pending')",
                                (r["trade_day"],r["symbol"],r["first_event_id"],r["created_at"]))

    def claim(self, now, owner, lease_seconds=60):
        if not owner or not 1 <= lease_seconds <= 3600:
            raise ValueError("invalid lease")
        t = stamp(now)
        until = stamp(instant(now) + timedelta(seconds=lease_seconds))
        day = instant(now).astimezone(TPE).date().isoformat()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            # A lost worker may already have performed an external request.
            # Never silently re-dispatch an ambiguous request.
            self.db.execute("UPDATE flow_jobs SET state='unknown',owner=NULL WHERE state='running' AND lease_until<=?", (t,))
            self.db.execute("UPDATE flow_jobs SET state='expired' WHERE state='pending' AND day<>?", (day,))
            r = self.db.execute("SELECT * FROM flow_jobs WHERE state='pending' AND day=? AND available<=? ORDER BY available,symbol LIMIT 1",(day,t)).fetchone()
            if r:
                self.db.execute("UPDATE flow_jobs SET state='running',owner=?,lease_until=? WHERE day=? AND symbol=?",
                                (owner,until,r["day"],r["symbol"]))
            self.db.commit()
            return dict(r) if r else None
        except BaseException:
            self.db.rollback()
            raise

    def checkpoint(self, day, symbol, owner, now, cursor, *, done=False):
        t = stamp(now)
        cur = self.db.execute("""UPDATE flow_jobs SET cursor=?,state=?,owner=NULL,lease_until=NULL
          WHERE day=? AND symbol=? AND state='running' AND owner=? AND lease_until>?""",
          (canonical(cursor),"done" if done else "pending",day,symbol,owner,t))
        if cur.rowcount != 1:
            raise ValueError("stale or foreign lease")

    def resolve_unknown(self, day, symbol, *, verified_no_request=False):
        # Explicit operator evidence is required before retrying a possibly
        # executed fetch. A durable cursor can be reconciled separately.
        if verified_no_request is not True:
            raise ValueError("verified no-request evidence required")
        cur=self.db.execute("UPDATE flow_jobs SET state='pending',lease_until=NULL WHERE day=? AND symbol=? AND state='unknown'",(day,symbol))
        if cur.rowcount != 1:
            raise ValueError("not unknown")

    def decide(self, *, decision_id, event_id, decided, quote_at, known_at,
               action, price=None, quantity=0, fee="0", reason):
        d,q,k=map(stamp,(decided,quote_at,known_at))
        if action not in {"BUY","SELL","SKIP"} or not reason or not decision_id:
            raise ValueError("invalid decision")
        if not q<=k<=d:
            raise ValueError("future or unavailable quote")
        if type(quantity) is not int or (action!="SKIP" and quantity<=0) or (action=="SKIP" and quantity!=0):
            raise ValueError("invalid quantity")
        p=None if action=="SKIP" else str(money(price,positive=True))
        cost=str(money(fee))
        self.db.execute("BEGIN IMMEDIATE")
        try:
            event=self.db.execute("SELECT * FROM events WHERE event_id=? AND kind='signal' AND signal_at<=? AND received_at<=?",(event_id,d,d)).fetchone()
            if not event or (event["published_at"] and event["published_at"]>d):
                raise ValueError("signal not available at decision")
            if action=="SELL":
                buy=self.db.execute("SELECT * FROM paper_decisions WHERE id=? AND action='BUY'",(decision_id.split(":exit:",1)[0],)).fetchone()
                if not buy or buy["event_id"]!=event_id or buy["quantity"]!=quantity or buy["decided"]>d:
                    raise ValueError("sell must reference matching prior full position")
            snapshot=canonical({"source":event["source"],"symbol":event["symbol"],"digest":event["digest"],
                                "received_at":event["received_at"],"context":json.loads(event["context_json"]) if event["context_json"] else None})
            self.db.execute("INSERT INTO paper_decisions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (decision_id,event_id,d,q,k,action,p,quantity,cost,reason,snapshot))
            if action=="SELL":
                entry_id=decision_id.split(":exit:",1)[0]
                if entry_id==decision_id:
                    raise ValueError("exit identifier must reference entry")
                total_cost=Decimal(buy["fee"])+Decimal(cost)
                net=(Decimal(p)-Decimal(buy["price"]))*quantity-total_cost
                self.db.execute("INSERT INTO paper_closes VALUES (?,?,?,?)",(entry_id,decision_id,str(net),str(total_cost)))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise


def read_view(path, route, day, symbol=None, limit=50):
    """Read-only, bounded data interface. Caller must enforce private auth."""
    from pathlib import Path
    if route not in {"signals","jobs","paper"}:
        raise ValueError("unknown route")
    from datetime import date
    if date.fromisoformat(day).isoformat()!=day or type(limit) is not int or not 1<=limit<=100:
        raise ValueError("invalid query")
    if symbol is not None and not re.fullmatch(r"[0-9A-Z]{4,8}",symbol):
        raise ValueError("invalid symbol")
    db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory=sqlite3.Row
    try:
        if route=="signals":
            sql="SELECT event_id,source,kind,trade_day,symbol,signal_at,received_at,published_at,flex_json FROM events WHERE trade_day=?"
            args=[day]
            if symbol:
                sql+=" AND symbol=?"; args.append(symbol)
            rows=db.execute(sql+" ORDER BY received_at,event_id LIMIT ?",args+[limit])
        elif route=="jobs":
            sql="SELECT day,symbol,event_id,available,state,cursor FROM flow_jobs WHERE day=?"
            args=[day]
            if symbol:
                sql+=" AND symbol=?";args.append(symbol)
            rows=db.execute(sql+" ORDER BY available,symbol LIMIT ?",args+[limit])
        else:
            sql="SELECT p.id,p.event_id,p.decided,p.action,p.price,p.quantity,p.fee,p.reason,c.net FROM paper_decisions p JOIN events e ON e.event_id=p.event_id LEFT JOIN paper_closes c ON c.exit_id=p.id WHERE e.trade_day=?"
            args=[day]
            if symbol:
                sql+=" AND e.symbol=?";args.append(symbol)
            rows=db.execute(sql+" ORDER BY p.decided,p.id LIMIT ?",args+[limit])
        return [dict(r) for r in rows]
    finally:
        db.close()

def ingest_batch(pipeline, store, *, day, symbol, owner, now, offset, trades, proofs=(), done=False):
    """Consume an already obtained FIFO page. Persist before advancing its cursor.

    The caller supplies a stable ordered source and actual observation times.
    Replayed rows are idempotent; no provider is contacted here.
    """
    if type(offset) is not int or offset < 0:
        raise ValueError("invalid FIFO offset")
    row=pipeline.db.execute("SELECT cursor,state,owner,lease_until FROM flow_jobs WHERE day=? AND symbol=?",(day,symbol)).fetchone()
    if not row or row["state"]!="running" or row["owner"]!=owner or row["lease_until"]<=stamp(now):
        raise ValueError("invalid active lease")
    previous=json.loads(row["cursor"]) if row["cursor"] else {"offset":0}
    if previous.get("offset")!=offset:
        raise ValueError("FIFO cursor mismatch")
    count=0
    for trade in trades:
        if trade.symbol!=symbol or str(trade.key[1])!=day or stamp(trade.observed_at)>stamp(now):
            raise ValueError("trade outside available stock/day")
        store.save(trade)
        count+=1
    for proof in proofs:
        if proof.symbol!=symbol or proof.minute.astimezone(TPE).date().isoformat()!=day or stamp(proof.observed_at)>stamp(now):
            raise ValueError("proof outside available stock/day")
        store.cover(proof)
        store.checkpoint(symbol,proof.minute,now)
    pipeline.checkpoint(day,symbol,owner,now,{"offset":offset+count},done=done)
    return offset+count


def make_read_app(path, *, bearer):
    """Private WSGI read adapter; bind behind an authenticated HTTPS server."""
    import hmac
    from urllib.parse import parse_qs
    if not isinstance(bearer,str) or len(bearer)<24:
        raise ValueError("private bearer of at least 24 characters required")
    def app(environ,start_response):
        def reply(status,body):
            data=canonical(body).encode("utf-8")
            start_response(status,[("Content-Type","application/json; charset=utf-8"),
                                   ("Cache-Control","no-store"),("Content-Length",str(len(data)))])
            return [data]
        if not hmac.compare_digest(environ.get("HTTP_AUTHORIZATION",""),"Bearer "+bearer):
            return reply("401 Unauthorized",{"error":"unauthorized"})
        if environ.get("REQUEST_METHOD")!="GET":
            return reply("405 Method Not Allowed",{"error":"method"})
        route=environ.get("PATH_INFO","").lstrip("/")
        if route not in {"signals","jobs","paper"}:
            return reply("404 Not Found",{"error":"route"})
        try:
            q=parse_qs(environ.get("QUERY_STRING",""),strict_parsing=True,max_num_fields=3)
            if set(q)-{"day","symbol","limit"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("query")
            rows=read_view(path,route,q["day"][0],q.get("symbol",[None])[0],int(q.get("limit",["50"])[0]))
            if route=="signals":
                for row in rows:
                    row["flex"]=json.loads(row.pop("flex_json"))
            return reply("200 OK",{"items":rows})
        except (ValueError,KeyError):
            return reply("400 Bad Request",{"error":"invalid query"})
        except (sqlite3.Error,OSError):
            return reply("503 Service Unavailable",{"error":"storage unavailable"})
    return app
