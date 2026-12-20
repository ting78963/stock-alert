"""Offline research handoff, FIFO checkpoints and paper ledger. No network or orders."""
from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
from zoneinfo import ZoneInfo

from money_flow_signal_archive_v1 import stamp, canonical

TPE = ZoneInfo("Asia/Taipei")


def instant(value):
    return datetime.fromisoformat(stamp(value))



class Pipeline:
    """Same SQLite file as Archive; one intent per stock/day, FIFO by arrival."""
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        from money_flow_chart_v1 import init_chart
        init_chart(self.db)
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS flow_trends (
            symbol TEXT, minute TEXT, cutoff TEXT, payload TEXT NOT NULL,
            PRIMARY KEY(symbol,minute,cutoff));
          CREATE TABLE IF NOT EXISTS flow_jobs (
            day TEXT, symbol TEXT, event_id TEXT NOT NULL, available TEXT NOT NULL,
            state TEXT NOT NULL, lease_until TEXT, owner TEXT, cursor TEXT,
            PRIMARY KEY(day,symbol));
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


def _has_strong_flex(value):
    if isinstance(value, dict):
        if value.get("type") == "text" and value.get("text") == "🔥 強勢辨識訊號 🔥":
            return True
        return any(_has_strong_flex(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_strong_flex(v) for v in value)
    return False


def _signal_display(row):
    """Project only facts preserved in the original delivered card."""
    context = json.loads(row.pop("context_json") or "{}")
    row["name"] = context.get("stock_name") or context.get("name") or None
    quality = context.get("line_quality_assessment_v1")
    row["quality"] = None
    if isinstance(quality, dict) and quality.get("schema") == "line_quality_v1" and quality.get("status") == "EVALUATED":
        if quality.get("six_advantage") is True and quality.get("hint") == "six_advantage":
            row["quality"] = "six_advantage"
        elif quality.get("core") is True and quality.get("hint") == "core":
            row["quality"] = "core"
    row["strong_signal"] = None
    indicators = context.get("line_indicator_snapshot_v1")
    if row["kind"] != "signal" or not isinstance(indicators, dict):
        return row
    liq = indicators.get("strong_liquidity")
    if not (indicators.get("strong_buy") is True and indicators.get("strong_technical") is True
            and isinstance(liq, dict) and liq.get("version") == "strong_liquidity_v1"
            and liq.get("status") == "PASS" and row["published_at"]
            and _has_strong_flex(json.loads(row["flex_json"]))):
        return row
    try:
        observed = stamp(liq["observed_at"])
        if not (observed <= row["published_at"] <= row["received_at"]
                and instant(observed).astimezone(TPE).date().isoformat() == row["trade_day"]):
            return row
    except (KeyError, ValueError, TypeError):
        return row
    row["strong_signal"] = {"status":"CONFIRMED","source":"original_flex",
                            "confirmed_at":row["published_at"],"available_at":row["received_at"]}
    return row


def read_view(path, route, day, symbol=None, limit=50, *, cutoff=None):
    """Read-only, bounded data interface. Caller must enforce private auth."""
    from pathlib import Path
    if route not in {"signals","jobs","paper","minutes","chart"}:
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
            now=stamp(datetime.now(timezone.utc))
            t=stamp(cutoff) if cutoff is not None else now
            if t>now: raise ValueError("future cutoff")
            sql="SELECT event_id,source,kind,trade_day,symbol,signal_at,received_at,published_at,flex_json,context_json FROM events WHERE trade_day=? AND received_at<=? AND signal_at<=?"
            args=[day,t,t]
            if symbol:
                sql+=" AND symbol=?"; args.append(symbol)
            return [_signal_display(dict(r)) for r in db.execute(sql+" ORDER BY signal_at,event_id LIMIT ?",args+[limit])]
        elif route=="minutes":
            if not symbol:
                raise ValueError("symbol required")
            from datetime import date, time, timedelta
            start=datetime.combine(date.fromisoformat(day),time.min,TPE)
            end=start+timedelta(days=1)
            sql="""SELECT minute,cutoff,payload FROM flow_trends t
                WHERE symbol=? AND minute>=? AND minute<? AND cutoff<=?
                AND cutoff=(SELECT MAX(n.cutoff) FROM flow_trends n
                  WHERE n.symbol=t.symbol AND n.minute=t.minute AND n.cutoff<=?)
                ORDER BY minute LIMIT ?"""
            now=stamp(datetime.now(timezone.utc))
            rows=db.execute(sql,(symbol,stamp(start),stamp(end),now,now,limit))
        elif route=="jobs":
            sql="SELECT day,symbol,event_id,available,state,cursor FROM flow_jobs WHERE day=?"
            args=[day]
            if symbol:
                sql+=" AND symbol=?";args.append(symbol)
            rows=db.execute(sql+" ORDER BY available,symbol LIMIT ?",args+[limit])
        else:
            sql="""SELECT p.id,p.account,p.at,p.symbol,p.action,p.shares,
                p.intent,r.status,r.detail FROM paper_decisions p
                LEFT JOIN paper_results r ON r.account=p.account AND r.id=p.id
                WHERE substr(datetime(p.at,'+8 hours'),1,10)=?"""
            args=[day]
            if symbol:
                sql+=" AND p.symbol=?";args.append(symbol)
            rows=db.execute(sql+" ORDER BY p.at,p.id LIMIT ?",args+[limit])
        return [dict(r) for r in rows]
    finally:
        db.close()

def ingest_batch(pipeline, store, *, day, symbol, owner, now, offset, trades, proofs=(), done=False):
    """Consume an already obtained FIFO page. Persist before advancing its cursor.

    The caller supplies a stable ordered source and actual observation times.
    Replayed rows are idempotent; no provider is contacted here.
    """
    now=instant(now)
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
        from money_flow_chart_v1 import save_group_chart
        save_group_chart(pipeline.db,store,symbol,proof.minute,now)
        # Recompute only the adjacent 10-minute window at the actual cutoff.
        # This is a new observation, never a rewrite of earlier cutoffs.
        from money_flow_v1 import Trend, totals, MINUTE
        trend=Trend()
        for i in range(9,-1,-1):
            minute=proof.minute-i*MINUTE
            snap=store.snapshot(symbol,minute,now)
            last=trend.push(minute,totals(snap) if snap["status"]=="complete" else None,as_of=now)
        # The last push contains the current state; retain only window metrics.
        result={k:(str(v) if v is not None and k in {"interval_net","intensity"} else v)
                for k,v in last.items() if k!="cumulative_net" and k!="cumulative_complete"}
        pipeline.db.execute("INSERT OR REPLACE INTO flow_trends VALUES (?,?,?,?)",
             (symbol,stamp(proof.minute),stamp(now),canonical(result)))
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
        if route not in {"signals","jobs","paper","minutes","chart","candidates"}:
            return reply("404 Not Found",{"error":"route"})
        try:
            q=parse_qs(environ.get("QUERY_STRING",""),strict_parsing=True,max_num_fields=4)
            if set(q)-{"day","symbol","limit","cutoff"} or any(len(v)!=1 for v in q.values()):
                raise ValueError("query")
            if route=="candidates":
                from money_flow_dot_v1 import read_candidates
                if set(q)-{"day","cutoff"}:raise ValueError("candidate cohort is not individually filtered")
                return reply("200 OK",read_candidates(path,day=q["day"][0],cutoff=q.get("cutoff",[None])[0]))
            if route=="chart":
                from money_flow_chart_v1 import read_chart
                if "limit" in q: raise ValueError("chart does not use limit")
                chart=read_chart(path,symbol=q["symbol"][0],day=q["day"][0],cutoff=q.get("cutoff",[None])[0])
                # Separate provisional observations from independently verified points.
                from money_flow_surface_collect_v1 import observed_series
                cutoff=q.get("cutoff",[None])[0] or datetime.now(timezone.utc)
                chart["observed_series"]=observed_series(path,symbol=q["symbol"][0],day=q["day"][0],cutoff=cutoff)
                return reply("200 OK",chart)
            if "cutoff" in q and route!="signals": raise ValueError("cutoff not supported for route")
            rows=read_view(path,route,q["day"][0],q.get("symbol",[None])[0],int(q.get("limit",["50"])[0]),cutoff=q.get("cutoff",[None])[0])
            if route=="signals":
                for row in rows:
                    row["flex"]=json.loads(row.pop("flex_json"))
            return reply("200 OK",{"items":rows})
        except (ValueError,KeyError):
            return reply("400 Bad Request",{"error":"invalid query"})
        except (sqlite3.Error,OSError):
            return reply("503 Service Unavailable",{"error":"storage unavailable"})
    return app

