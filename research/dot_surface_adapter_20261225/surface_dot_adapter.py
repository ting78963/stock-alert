"""Read-only Surface to DOT evidence. No network, account or source DB writes."""
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

UNKNOWN = "UNKNOWN"
UTC = timezone.utc


def connect(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory=sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def stamp(value):
    if not value or value==UNKNOWN: raise ValueError("missing timestamp")
    t=datetime.fromisoformat(value) if isinstance(value,str) else value
    if not isinstance(t,datetime) or t.utcoffset() is None: raise ValueError("timezone required")
    return t.astimezone(UTC).isoformat(timespec="microseconds")


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),
        ensure_ascii=False,default=str).encode()).hexdigest()


def signal_row(row):
    """Preserve all three source clocks. Missing or conflicting clocks quarantine."""
    r=dict(row)
    out=dict(id="signal:"+str(r["event_id"]),kind="signal",symbol=r.get("symbol"),
        source_evidence={"table":"events","event_id":r["event_id"],"digest":r.get("digest")},
        source=r.get("source"),trade_day=r.get("trade_day"))
    try:
        s,p,a=map(stamp,(r.get("signal_at"),r.get("published_at"),r.get("received_at")))
        if not s<=p<=a: raise ValueError("signal chronology")
        out.update(signal_at=s,published_at=p,received_at=a,event_time=s,available_at=a)
    except (ValueError,TypeError):
        out.update(event_time=UNKNOWN,available_at=UNKNOWN,signal_at=r.get("signal_at"),
            published_at=r.get("published_at"),received_at=r.get("received_at"))
    return out


def trade_row(row):
    """A trade proves a print, never executable liquidity."""
    r=dict(row)
    out=dict(id=f'trade:{r["day"]}:{r["symbol"]}:{r["serial"]}:{r["revision"]}',
        kind="trade",symbol=r["symbol"],revision=r["revision"],price=r["price"],
        shares=r["shares"],side=r["side"],source_evidence={"table":"observations",
        "serial":r["serial"],"revision":r["revision"]})
    try:
        market,known=stamp(r["traded"]),stamp(r["observed"])
        if market>known: raise ValueError("trade chronology")
        out.update(event_time=market,available_at=known)
    except (ValueError,TypeError):
        out.update(event_time=UNKNOWN,available_at=UNKNOWN)
    return out


def quote_proxy(payload, observed, *, symbol, day, action, contract=None, limit_evidence=None):
    """Return a conservative DOT quote proxy only with independently verified
    book timestamp, size unit and per-snapshot limit evidence. No defaults.
    traded_at is the DOT gate's legacy field for the verified quote event time.
    It is explicitly a quote proxy, never evidence of a real trade or fill.
    """
    unknown={"status":UNKNOWN}
    if not contract or not limit_evidence or action not in ("BUY","SELL"): return unknown
    if not contract.get("evidence_ref") or not limit_evidence.get("evidence_ref"): return unknown
    if type(limit_evidence.get("locked")) is not bool: return unknown
    if limit_evidence.get("snapshot_sha256")!=digest(payload): return unknown
    if payload.get("symbol")!=symbol or payload.get("date")!=day: return unknown
    if payload.get("isContinuous") is not True or payload.get("isTrial") is not False: return unknown
    try:
        scale=contract["size_to_shares"]
        if type(scale) is not int or scale<=0: return unknown
        field=contract["book_time_field"];unit=contract["time_unit"]
        if unit not in ("us","ms"): return unknown
        raw=payload[field]
        if type(raw) is not int: return unknown
        market=stamp(datetime(1970,1,1,tzinfo=UTC)+timedelta(microseconds=raw*(1000 if unit=="ms" else 1)))
        known=stamp(observed)
        if market>known: return unknown
        from zoneinfo import ZoneInfo
        if datetime.fromisoformat(market).astimezone(ZoneInfo("Asia/Taipei")).date().isoformat()!=day: return unknown
        side="ASK" if action=="BUY" else "BID"
        levels=payload["asks" if side=="ASK" else "bids"]
        level=levels[0]
        cents=Decimal(str(level["price"]))*100
        qty=Decimal(str(level["size"]))*scale
        bid=Decimal(str(payload["bids"][0]["price"]))
        ask=Decimal(str(payload["asks"][0]["price"]))
        if not bid.is_finite() or not ask.is_finite() or bid<=0 or ask<=0 or bid>ask: return unknown
        if not cents.is_finite() or not qty.is_finite() or cents!=cents.to_integral_value() or qty!=qty.to_integral_value():
            return unknown
        if cents<=0 or qty<=0: return unknown
    except (KeyError,IndexError,TypeError,ValueError,OverflowError,InvalidOperation):
        return unknown
    return dict(symbol=symbol,traded_at=market,available_at=known,side=side,price_cents=int(cents),
        executable_shares=int(qty),limit_locked=limit_evidence["locked"],
        source_evidence={"kind":"verified_quote_snapshot_proxy","snapshot_sha256":digest(payload),
            "book_contract":contract["evidence_ref"],"limit_evidence":limit_evidence["evidence_ref"]},
        time_basis="quote_snapshot_not_trade")


def read_signals(path):
    with closing(connect(path)) as db:
        for row in db.execute("SELECT * FROM events WHERE kind='signal' ORDER BY received_at,event_id"):
            yield signal_row(row)


def read_trades(path,day,symbol):
    with closing(connect(path)) as db:
        for row in db.execute("""SELECT * FROM observations WHERE day=? AND symbol=?
            ORDER BY observed,serial,revision""",(day,symbol)):
            yield trade_row(row)


def read_quote_snapshots(stage,symbol,day):
    """Keep raw book local. Observation time is not a proven book event time."""
    with closing(connect(stage)) as db:
        for row in db.execute("""SELECT observed,payload FROM raw_responses
          WHERE symbol=? AND endpoint='stock/intraday/quote' ORDER BY observed""",(symbol,)):
            q=json.loads(row["payload"])
            if q.get("symbol")==symbol and q.get("date")==day:
                yield q,stamp(row["observed"])

