"""Independent research receipt transfer primitives; no live network client.
Producer reads existing receipt files; receiver records actual acquisition time.
Deploy only with separately reviewed private HTTPS and an ingest-only secret.
"""
from datetime import datetime,timezone
from hashlib import sha256
import hmac
import json
from pathlib import Path
import sqlite3
import uuid

from money_flow_signal_archive_v1 import Archive,canonical,stamp
from money_flow_b_receipt_v1 import capture_b_success
from money_flow_delivery_import_v1 import import_receipt

MAX_BYTES=240_000
SCHEMA="money-flow-handoff-v1"
B_REQUIRED={"schema","signal_class","date","stock_id","recognition_time","live_known_time",
          "line_sent","flex_v3_sent","line_retry_key","flex_v3_sent_at_utc","line_flex_v3_snapshot"}
B_OPTIONAL={"recognition_source","recognition_price","recognition_gain_pct","stock_name",
            "line_indicator_snapshot_v1","line_quality_assessment_v1"}
LINE_FIELDS={"schema","source","kind","trade_day","retry","offset","total","symbol",
             "signal_at","published_at","context","messages"}
VCP_CONTEXT={"name","pivot","price","change_pct","vol_ratio","volume_zhang","recognition_time"}

class Conflict(ValueError):pass

def _bytes(value):
    raw=canonical(value).encode("utf-8")
    if len(raw)>MAX_BYTES:raise ValueError("handoff payload exceeds bound")
    return raw

def pack(kind,record):
    if not isinstance(record,dict):raise ValueError("record object required")
    if kind=="B":
        if not B_REQUIRED<=set(record) or record["line_sent"] is not True or record["flex_v3_sent"] is not True:
            raise ValueError("not a persisted B success")
        payload={k:record[k] for k in B_REQUIRED|B_OPTIONAL if k in record}
        retry=record["line_retry_key"];source="B"
    elif kind=="DELIVERY":
        if set(record)!=LINE_FIELDS or record["schema"]!="money_flow_delivery_receipt_v1":
            raise ValueError("invalid delivery receipt fields")
        if (record["source"],record["kind"]) not in {("VCP","signal"),("VCP","eod"),("F15","eod"),("AI","signal"),("AI","research"),("RPT","eod")}:
            raise ValueError("invalid delivery source")
        if record["source"] == "RPT":
            import re
            ctx=record["context"]
            if not isinstance(ctx,dict) or set(ctx)!={"report_type"} or not isinstance(ctx["report_type"],str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}",ctx["report_type"]):
                raise ValueError("invalid report context")
        elif not isinstance(record["context"],dict) or set(record["context"])-VCP_CONTEXT or (
            record["kind"]=="eod" and record["context"]):
            raise ValueError("invalid receipt context")
        payload=record.copy();retry=record["retry"];source=record["source"]
    else:raise ValueError("unsupported handoff kind")
    if not isinstance(retry,str) or str(uuid.UUID(retry))!=retry:raise ValueError("invalid retry identity")
    content={"schema":SCHEMA,"transfer_id":source+":"+retry,"kind":kind,"payload":payload}
    return {**content,"digest":sha256(_bytes(content)).hexdigest()}

def validate(envelope):
    if not isinstance(envelope,dict) or set(envelope)!={"schema","transfer_id","kind","payload","digest"}:
        raise ValueError("invalid envelope")
    _bytes(envelope)
    predicted=pack(envelope["kind"],envelope["payload"])
    if canonical(predicted)!=canonical(envelope):
        raise ValueError("handoff identity, fields or digest mismatch")
    return envelope

def read_record(path):
    """Bounded read of one explicit source file. No enumeration or production writes."""
    with Path(path).open("rb") as f:
        raw=f.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES:raise ValueError("source record exceeds bound")
    return json.loads(raw)

class Outbox:
    """Independent local SQLite spool. ACK never deletes or rewrites original source."""
    def __init__(self,path):
        self.db=sqlite3.connect(path,timeout=5,isolation_level=None)
        self.db.row_factory=sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS handoff_outbox (
           id TEXT PRIMARY KEY,digest TEXT NOT NULL,payload TEXT NOT NULL,
           created_at TEXT NOT NULL,acked_at TEXT)""")

    def close(self):self.db.close()

    def stage(self,kind,record):
        e=validate(pack(kind,record));raw=canonical(e)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            old=self.db.execute("SELECT digest FROM handoff_outbox WHERE id=?",(e["transfer_id"],)).fetchone()
            if old:
                if old["digest"]!=e["digest"]:raise Conflict("immutable outbox conflict")
                self.db.commit();return False
            self.db.execute("INSERT INTO handoff_outbox VALUES (?,?,?,?,NULL)",
                            (e["transfer_id"],e["digest"],raw,stamp(datetime.now(timezone.utc))))
            self.db.commit();return True
        except BaseException:
            self.db.rollback();raise

    def stage_file(self,kind,path):return self.stage(kind,read_record(path))

    def deliver_once(self,send):
        """Caller supplies transport, retries/backoff; one pending entry per call.
        Never ACK on timeout, invalid/mismatched response or explicit conflict.
        """
        row=self.db.execute("SELECT * FROM handoff_outbox WHERE acked_at IS NULL ORDER BY created_at,rowid LIMIT 1").fetchone()
        if not row:return "EMPTY"
        result=send(json.loads(row["payload"]))
        expected={"status":"ACK","transfer_id":row["id"],"digest":row["digest"]}
        if result!=expected:raise ValueError("no matching durable ACK")
        self.db.execute("UPDATE handoff_outbox SET acked_at=? WHERE id=? AND digest=? AND acked_at IS NULL",
                        (stamp(datetime.now(timezone.utc)),row["id"],row["digest"]))
        return "ACK"

def receive(archive,envelope):
    """Reserve immutable operation before importing. ACK only after all pages.
    If a process stops before ACK, retry resumes idempotently. A new page's
    received_at is taken at import, never a time supplied by the producer.
    """
    e=validate(envelope);db=archive.db
    db.execute("""CREATE TABLE IF NOT EXISTS handoff_inbox (
       id TEXT PRIMARY KEY,digest TEXT NOT NULL,payload TEXT NOT NULL,
       first_seen_at TEXT NOT NULL,acked_at TEXT)""")
    db.execute("BEGIN IMMEDIATE")
    try:
        old=db.execute("SELECT digest,acked_at FROM handoff_inbox WHERE id=?",(e["transfer_id"],)).fetchone()
        if old and old["digest"]!=e["digest"]:raise Conflict("immutable inbox conflict")
        if not old:
            db.execute("INSERT INTO handoff_inbox VALUES(?,?,?,?,NULL)",
                (e["transfer_id"],e["digest"],canonical(e),stamp(datetime.now(timezone.utc))))
        db.commit()
    except BaseException:
        db.rollback();raise
    ack={"status":"ACK","transfer_id":e["transfer_id"],"digest":e["digest"]}
    if old and old["acked_at"]:return ack
    if e["kind"]=="B":capture_b_success(archive,e["payload"])
    else:import_receipt(archive,e["payload"])
    db.execute("UPDATE handoff_inbox SET acked_at=COALESCE(acked_at,?) WHERE id=? AND digest=?",
               (stamp(datetime.now(timezone.utc)),e["transfer_id"],e["digest"]))
    return ack

def make_ingest_app(path,*,bearer):
    """Opt-in receiver WSGI adapter, separate from existing GET-only website.
    No HTTP server started here. Requires private HTTPS, independent secret.
    """
    if not isinstance(bearer,str) or len(bearer)<24:raise ValueError("strong ingest bearer required")
    expected=("Bearer "+bearer).encode("utf-8")
    def app(environ,start_response):
        def reply(status,body):
            raw=canonical(body).encode("utf-8")
            start_response(status,[("Content-Type","application/json; charset=utf-8"),
                ("Cache-Control","no-store"),("Content-Length",str(len(raw)))])
            return [raw]
        header=environ.get("HTTP_AUTHORIZATION","")
        if not isinstance(header,str) or not hmac.compare_digest(header.encode("utf-8"),expected):
            return reply("401 Unauthorized",{"error":"unauthorized"})
        if environ.get("PATH_INFO")!="/receipts":return reply("404 Not Found",{"error":"route"})
        if environ.get("REQUEST_METHOD")!="POST":return reply("405 Method Not Allowed",{"error":"method"})
        if environ.get("CONTENT_TYPE","").split(";")[0].strip()!="application/json":
            return reply("415 Unsupported Media Type",{"error":"content type"})
        try:
            n=int(environ.get("CONTENT_LENGTH",""))
            if n<=0 or n>MAX_BYTES:return reply("413 Payload Too Large",{"error":"size"})
            raw=environ["wsgi.input"].read(n)
            if len(raw)!=n:raise ValueError("incomplete body")
            env=json.loads(raw);validate(env)
            archive=Archive(path)
            try:result=receive(archive,env)
            finally:archive.close()
            return reply("200 OK",result)
        except Conflict:return reply("409 Conflict",{"error":"identity conflict"})
        except (ValueError,KeyError,TypeError):return reply("400 Bad Request",{"error":"invalid receipt"})
        except (sqlite3.Error,OSError):return reply("503 Service Unavailable",{"error":"storage unavailable"})
    return app
