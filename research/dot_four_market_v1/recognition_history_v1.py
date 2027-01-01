"""Point-in-time recognition history for DOT proposals. Read-only sources; no trades."""
import gzip
import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from engine import TZ, at, ts, digest
from governance_v1 import require

VERSION = "dot-recognition-history.v1"


def market_time(day, value):
    if not value:
        return None
    try:
        if len(value) <= 8:
            return ts(datetime.fromisoformat(day+"T"+value+"+08:00"))
        return ts(value)
    except (TypeError,ValueError):
        return None


def load_caches(directory):
    """Only content-addressed, locally captured snapshots. Never backdate receipt."""
    out=[]
    for p in sorted(Path(directory).glob("history-*.json.gz")):
        raw=gzip.decompress(p.read_bytes())
        sha=hashlib.sha256(raw).hexdigest()
        require(p.name=="history-"+sha+".json.gz","cache integrity")
        doc=json.loads(raw)
        require(doc["schema"]=="dot.recognition-history.v1","cache version")
        out.append((ts(doc["captured_at"]),sha,doc))
    return sorted(out,key=lambda x:x[0])


def build_history(symbol, cutoff, calendar, caches, local_rows):
    cutoff=ts(cutoff)
    day=datetime.fromisoformat(cutoff).astimezone(TZ).date().isoformat()
    require(calendar==sorted(set(calendar)) and day in calendar,"verified session calendar required")
    eligible=[x for x in caches if x[0]<=cutoff]
    cache=eligible[-1] if eligible else None
    rows=[];bars=[]
    if cache:
        captured,sha,doc=cache
        for r in doc["events"]:
            if r["symbol"]!=symbol or r["source"]=="V_INDEX":continue
            if r["day"]>day:continue
            market=market_time(r["day"],r.get("time"))
            published=market_time(r["day"],r.get("published"))
            if (market and market>cutoff) or (published and published>cutoff):continue
            if r["day"]==day and not market:continue
            rows.append(dict(day=r["day"],kind=r["kind"],status=r["status"],market_at=market,
                published_at=published,price=r.get("price"),available_at=captured,
                source=r["source"],source_sha256=r["sha256"],source_dry_run=r.get("dry_run"),
                f15_sha256=r.get("f15_sha256"),f15_built_at=r.get("f15_built_at"),
                f15_proxy_price=r.get("f15_proxy_price"),f15_price_basis=r.get("f15_price_basis")))
        bars=[dict(r,available_at=captured) for r in doc["bars"]
              if r["symbol"]==symbol and r["day"]<day and at(r["day"],"13:30:00")<=cutoff]
    for r in local_rows:
        if r.get("symbol")!=symbol or r.get("kind")!="signal" or r.get("source") not in ("B","VCP"):continue
        try:
            signal_at,published,received=map(ts,(r["signal_at"],r["published_at"],r["received_at"]))
            if not signal_at<=published<=received<=cutoff:continue
            s=dict(signal_at=signal_at,published_at=published,available_at=received,trade_day=r["trade_day"])
            if s["trade_day"]>day:continue
            ctx=json.loads(r.get("context_json") or "{}")
        except (KeyError,ValueError,TypeError):continue
        kind=ctx.get("signal_class") or ("VCP" if r["source"]=="VCP" else None)
        if kind not in ("P1","A","B","C","VCP"):continue
        rows.append(dict(day=s["trade_day"],kind=kind,status="FORMAL",market_at=s["signal_at"],
            published_at=s["published_at"],price=ctx.get("recognition_price"),
            available_at=s["available_at"],source="SURFACE_RELAY",
            source_sha256=r.get("digest"),event_id=r.get("event_id")))
    # Preserve sources and types; count a stock only once per session and status.
    rows.sort(key=lambda r:(r["day"],r["status"],r["market_at"] or "",r["kind"],r["source"]))
    groups={}
    for r in rows:
        groups.setdefault((r["day"],r["status"]),[]).append(r)
    days=sorted({d for (d,s) in groups if s=="FORMAL"})
    idx=calendar.index(day)
    windows={}
    for n in (5,10,20):
        window=set(calendar[max(0,idx-n+1):idx+1])
        windows[str(n)]=dict(observed_days=sum(d in window for d in days),
            start=min(window),calendar_complete=len(window)==n,coverage="UNVERIFIED")
    formal=[r for r in rows if r["status"]=="FORMAL"]
    from decimal import Decimal, InvalidOperation
    def price_value(v):
        try:
            n=Decimal(str(v))
            return float(n) if n.is_finite() and n>0 else None
        except (InvalidOperation,ValueError,TypeError):return None
    prices={}
    for r in formal:
        price=price_value(r["price"])
        if price is not None and r["market_at"]:
            prices.setdefault(r["day"],price)
    proxy={}
    for r in formal:
        if r.get("f15_built_at") and ts(r["f15_built_at"])<=cutoff:
            value=price_value(r.get("f15_proxy_price"))
            if value is not None and r.get("f15_price_basis"):
                proxy.setdefault(r["day"],dict(price=value,basis=r["f15_price_basis"]))
    path=[dict(day=d,price=prices.get(d),f15_proxy=proxy.get(d)) for d in days]
    vals=[p["price"] for p in path]
    rebound=None
    if len(vals)>=3 and all(v is not None for v in vals):
        rebound=vals[-2]<max(vals[:-2]) and vals[-1]>vals[-2]
    result=dict(version=VERSION,symbol=symbol,asof=cutoff,cache_sha256=cache[1] if cache else None,
        coverage="ARCHIVE_PLUS_RELAY" if cache else "RELAY_ONLY",
        lifetime_observed_days=len(days),windows=windows,
        recent_second={str(n):len(days)>=2 and days[-1]==day and
            windows[str(n)]["observed_days"]==2 for n in (5,10)},
        pullback_restrength=rebound,price_path=path,
        events=[dict(day=d,status=s,records=rs) for (d,s),rs in sorted(groups.items())],
        prior_daily_path=sorted(bars,key=lambda r:r["day"])[-20:],
        price_scale="RAW_UNADJUSTED",completeness="UNKNOWN")
    return dict(result,sha256=digest(result))


class HistoryReader:
    def __init__(self,surface_path,cache_dir,calendar):
        self.surface_path=Path(surface_path)
        self.cache_dir=Path(cache_dir)
        self.calendar=calendar
        self._files=None;self._caches=[]
    def __call__(self,signal,cutoff):
        files=tuple(sorted(p.name for p in self.cache_dir.glob("history-*.json.gz")))
        if files!=self._files:
            self._caches=load_caches(self.cache_dir);self._files=files
        db=sqlite3.connect(self.surface_path.resolve().as_uri()+"?mode=ro",uri=True)
        db.row_factory=sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            rows=[dict(r) for r in db.execute("SELECT * FROM events WHERE symbol=? AND kind='signal'",
                                               (signal["symbol"],))]
        finally:db.close()
        return build_history(signal["symbol"],cutoff,self.calendar,self._caches,rows)


def verify_history(history,symbol,cutoff):
    require(history["symbol"]==symbol and ts(history["asof"])<=ts(cutoff),"history clock")
    body={k:v for k,v in history.items() if k!="sha256"}
    require(digest(body)==history["sha256"],"history hash")
