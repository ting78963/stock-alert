"""Opt-in Surface collection. No request without current quota evidence and explicit activation.

Pages are observations, not independent completeness proofs. A successful page
never manufactures Coverage. The chart can separately expose provisional values.
"""
import argparse
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import shutil
import time as clock
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from money_flow_budget_v1 import Budget, load_evidence
from money_flow_fugle_probe_v1 import BASE
from money_flow_pipeline_v1 import Pipeline
from money_flow_signal_archive_v1 import Archive, stamp
from money_flow_v1 import ResearchStore, Trade, side_of, CUTS, MINUTE

TPE = ZoneInfo("Asia/Taipei")
PROFILE = "surface-collector.dpapi.json"


def session_open(now):
    if now.utcoffset() is None:
        raise ValueError("timezone required")
    local = now.astimezone(TPE)
    return local.weekday() < 5 and time(9) <= local.time().replace(tzinfo=None) < time(13, 35)


def parse_page(symbol, day, rows, observed, unit):
    """Validate an entire page before persisting; never backdate observation time."""
    if type(unit) is not int or unit <= 0 or observed.utcoffset() is None:
        raise ValueError("verified unit and observation time required")
    result = []
    previous = None
    for row in rows:
        serial = str(row["serial"])
        if serial == "99999999":  # non-regular closing record
            continue
        raw_time = int(row["time"])
        at = datetime.fromtimestamp(raw_time / 1_000_000, timezone.utc)
        if (at.astimezone(TPE).date().isoformat() != day or at > observed
            or (previous is not None and raw_time < previous)):
            raise ValueError("invalid trade chronology")
        previous = raw_time
        price = Decimal(str(row["price"]))
        size = Decimal(str(row["size"]))
        if not size.is_finite() or size <= 0 or size != size.to_integral_value():
            raise ValueError("invalid size")
        result.append(Trade(symbol, serial, at, observed, price,
                            int(size) * unit, side_of(price, row.get("bid"), row.get("ask"))))
    return result


class FuglePages:
    """Single-page HTTP adapter. All attempts reserve the same durable budget first."""
    def __init__(self, evidence_path, budget_path, key, *, policy_loader=load_evidence, before_send=lambda: None):
        self.policy_loader=policy_loader
        self.before_send=before_send
        self.evidence_path = Path(evidence_path)
        try:
            self.evidence = self.policy_loader(self.evidence_path, clock.time())
        except OSError:
            raise ValueError("quota evidence unavailable") from None
        if not key:
            raise ValueError("missing credential")
        self.key = key
        self.budget = Budget(budget_path, self.evidence)

    def close(self):
        self.budget.close()

    def fetch(self, symbol, day, offset):
        if self.policy_loader(self.evidence_path, clock.time()) != self.evidence:
            raise ValueError("quota evidence changed")
        if (self.evidence.get("policy_type") == "owner_approved_long_v1" and day != datetime.now(TPE).date().isoformat()) or (self.evidence.get("policy_type") != "owner_approved_long_v1" and day not in self.evidence.get("allowed_trading_dates", self.evidence.get("verified_trading_dates", []))):
            raise ValueError("verified trading date required")
        status, _ = self.budget.reserve(clock.time())
        if status != "reserved":
            return None  # no HTTP request; next loop may resume
        url = BASE + symbol + "?" + urllib.parse.urlencode(
            {"offset": offset, "limit": 500, "sort": "asc"})
        req = urllib.request.Request(url, headers={"X-API-KEY": self.key, "Accept": "application/json"})
        try:
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *args, **kwargs):
                    return None
            opener=urllib.request.build_opener(NoRedirect())
            self.before_send()
            with opener.open(req, timeout=12) as response:
                raw=response.read(2_000_001)
                if len(raw)>2_000_000:
                    raise ValueError("oversized response")
                body=json.loads(raw)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                if hasattr(self.budget, "on_429"): self.budget.on_429(exc.headers.get("Retry-After"))
                else: self.budget.backoff(clock.time())
            raise ValueError("provider_http_"+str(exc.code)) from None
        except (OSError, ValueError):
            raise ValueError("provider_transport_error") from None
        if body.get("symbol") != symbol or body.get("date") != day or not isinstance(body.get("data"), list):
            raise ValueError("provider_identity_error")
        return body["data"], datetime.now(timezone.utc), self.evidence.get("shares_per_unit")


class SurfaceCollector:
    """One bounded page per round, FIFO across tracked symbols, restart-safe cursor.

    The receipt archive owns the tracking list. A page is committed before its
    cursor. Replaying a page is idempotent. An ambiguous provider failure leaves
    the cursor unchanged. No independent coverage is inferred from pagination.
    """
    def __init__(self, path):
        self.path = Path(path)
        self.archive = Archive(self.path)
        self.pipeline = Pipeline(self.path)
        self.store = ResearchStore(self.path)
        self.pipeline.db.execute("CREATE INDEX IF NOT EXISTS surface_observed_lookup ON observations(symbol,traded,observed)")
        self.pipeline.db.execute("""CREATE TABLE IF NOT EXISTS surface_minute_provisional (
            symbol TEXT, minute TEXT, observed TEXT, payload TEXT NOT NULL,
            PRIMARY KEY(symbol,minute,observed))""")
        self.pipeline.db.execute("""CREATE TABLE IF NOT EXISTS surface_flow_cursor (
            day TEXT, symbol TEXT, offset INTEGER NOT NULL DEFAULT 0,
            last_attempt TEXT, last_market_us INTEGER, status TEXT NOT NULL,
            PRIMARY KEY(day,symbol))""")

    def close(self):
        self.store.close()
        self.pipeline.close()
        self.archive.close()

    def step(self, now, provider):
        if not session_open(now):
            return "outside_session"
        # Keep room for SQLite journals and the rest of the private SSD.
        if shutil.disk_usage(self.path.parent).free < 1024**3:
            return "disk_guard"
        day = now.astimezone(TPE).date().isoformat()
        db = self.pipeline.db
        # All original delivered signal types can start Surface research.
        # Preserve each event in Archive; one queue entry per stock/day.
        db.execute("""INSERT OR IGNORE INTO flow_jobs(day,symbol,event_id,available,state)
            SELECT trade_day,symbol,event_id,received_at,'pending' FROM events
            WHERE trade_day=? AND kind='signal' AND symbol IS NOT NULL
              AND source IN ('P1','A','B','C') AND received_at<=?
            ORDER BY received_at,event_id""",(day,stamp(now)))
        # Only real, already received signal intents; no future events.
        row = db.execute("""SELECT j.symbol, c.offset, c.last_market_us
            FROM flow_jobs j JOIN events e ON e.event_id=j.event_id AND e.kind='signal' AND e.source IN ('P1','A','B','C') LEFT JOIN surface_flow_cursor c
              ON c.day=j.day AND c.symbol=j.symbol
            WHERE j.day=? AND j.available<=?
              AND (c.last_attempt IS NULL OR c.last_attempt<=?
                   OR (c.status='page_saved' AND c.last_attempt<=?))
            ORDER BY COALESCE(c.last_attempt,''), j.available, j.symbol LIMIT 1""",
            (day, stamp(now), stamp(now-timedelta(seconds=60)), stamp(now-timedelta(seconds=2)))).fetchone()
        if not row:
            return "idle"
        symbol, offset, last = row["symbol"], row["offset"] or 0, row["last_market_us"]
        db.execute("""INSERT INTO surface_flow_cursor(day,symbol,offset,last_attempt,status)
            VALUES(?,?,?,?, 'checking') ON CONFLICT(day,symbol) DO UPDATE SET
            last_attempt=excluded.last_attempt,status='checking'""", (day,symbol,offset,stamp(now)))
        try:
            page = provider.fetch(symbol, day, offset)
            if page is None:
                db.execute("UPDATE surface_flow_cursor SET status='budget_wait' WHERE day=? AND symbol=?", (day,symbol))
                return "budget_wait"
            rows, observed, unit = page
            trades = parse_page(symbol, day, rows, observed, unit)
            market_times = [int(t.traded_at.timestamp()*1_000_000) for t in trades]
            if market_times and (market_times != sorted(market_times) or
                                 (last is not None and market_times[0] < last)):
                raise ValueError("page_order_changed")
            if len({t.serial for t in trades}) != len(trades):
                raise ValueError("duplicate_serial_in_page")
            self.store.save_many(trades)
            affected={t.traded_at.astimezone(TPE).replace(second=0,microsecond=0) for t in trades}
            # An empty tail page can close the last observed minute. This is
            # still provisional pagination evidence, never independent proof.
            if not rows and last is not None:
                tail=datetime.fromtimestamp(last/1_000_000,timezone.utc).astimezone(TPE).replace(second=0,microsecond=0)
                if tail+MINUTE<=observed:
                    affected.add(tail)
            for minute in sorted(affected):
                project_minute(db,symbol,minute,observed)
            # Offset counts raw rows, including the excluded closing record.
            db.execute("""UPDATE surface_flow_cursor SET offset=?,last_market_us=?,status=?
                WHERE day=? AND symbol=?""", (offset+len(rows), market_times[-1] if market_times else last,
                "page_saved" if rows else "awaiting_new_trades",day,symbol))
            return "page_saved" if rows else "awaiting_new_trades"
        except Exception:
            if getattr(provider, "strict_errors", False): raise
            db.execute("UPDATE surface_flow_cursor SET status='unknown' WHERE day=? AND symbol=?", (day,symbol))
            # Provider failures never affect receipt collection or production.
            return "unknown"


def project_minute(db,symbol,minute,observed):
    """Materialize only the affected minute; retain actual observation cutoffs."""
    from bisect import bisect_right
    from money_flow_v1 import compact
    start,end,known=stamp(minute),stamp(minute+MINUTE),stamp(observed)
    rows=db.execute("""SELECT price,shares,side,traded FROM observations o
      WHERE symbol=? AND traded>=? AND traded<? AND observed<=?
      AND NOT EXISTS (SELECT 1 FROM observations n WHERE n.symbol=o.symbol
        AND n.day=o.day AND n.serial=o.serial AND n.revision>o.revision AND n.observed<=?)
      ORDER BY traded,serial""",(symbol,start,end,known,known))
    bins={}
    price=None
    for p,q,side,_ in rows:
        p=Decimal(p)
        price=str(p)
        amount=p*q
        bucket=bins.setdefault((bisect_right(CUTS,amount),side),[Decimal(0),0,0])
        bucket[0]+=amount
        bucket[1]+=1
        bucket[2]+=q
    payload={"price":price,"bins":json.loads(compact({"status":"UNVERIFIED","bins":bins}))["bins"]}
    db.execute("INSERT OR REPLACE INTO surface_minute_provisional VALUES (?,?,?,?)",
               (symbol,start,known,json.dumps(payload,separators=(",",":"))))


def observed_series(path, *, symbol, day, cutoff):
    """Provisional first-hand observations, independent of verified chart points."""
    from datetime import date
    import re
    from money_flow_chart_v1 import GROUPS
    from money_flow_v1 import Trend
    if not re.fullmatch(r"[0-9A-Z]{4,8}", symbol):
        raise ValueError("invalid symbol")
    d = date.fromisoformat(day)
    end = datetime.fromisoformat(stamp(cutoff))
    if end > datetime.now(timezone.utc):
        raise ValueError("future cutoff")
    start = datetime.combine(d, time(9), TPE)
    stop = min(datetime.combine(d, time(13,30), TPE), end)
    db = sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True)
    try:
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='surface_minute_provisional'").fetchone()
        rows=[] if not exists else db.execute("""SELECT minute,observed,payload FROM surface_minute_provisional t
          WHERE symbol=? AND minute>=? AND minute<? AND observed<=?
          AND observed=(SELECT MAX(n.observed) FROM surface_minute_provisional n
            WHERE n.symbol=t.symbol AND n.minute=t.minute AND n.observed<=?)
          ORDER BY minute""",(symbol,stamp(start),stamp(stop),stamp(end),stamp(end))).fetchall()
        by_minute={minute:(known,json.loads(payload)) for minute,known,payload in rows}
        engines={name:Trend() for name in GROUPS}
        seen_groups={name:False for name in GROUPS}
        out=[]
        m=start
        while m+MINUTE<=stop:
            row=by_minute.get(stamp(m))
            point={"minute":stamp(m),"status":"UNVERIFIED" if row else "UNKNOWN",
                   "known_at":row[0] if row else None,"price":row[1]["price"] if row else None,"groups":{}}
            closed=bool(row and row[0]>=stamp(m+MINUTE))
            if row and not closed:
                point["status"]="PARTIAL"
            gross=sum((Decimal(b[2]) for b in row[1]["bins"]),Decimal(0)) if closed else None
            for name,selected in GROUPS.items():
                group=[] if not closed else [b for b in row[1]["bins"] if b[0] in selected]
                directional=[b for b in group if b[1] in ("buy","sell")]
                group_status=("MISSING_MINUTE" if not closed else "NO_OBSERVED_GROUP_TRADES" if not group else
                              "UNKNOWN_DIRECTION" if any(b[1]=="unknown" for b in group) else "OBSERVED_GROUP_TRADES")
                net=None if not directional else sum((Decimal(b[2])*(1 if b[1]=="buy" else -1) for b in directional),Decimal(0))
                if directional:seen_groups[name]=True
                value=None if net is None else {"symbol":symbol,"observed_at":datetime.fromisoformat(row[0]),
                                                "net":net,"gross":gross}
                result=engines[name].push_observed(m,value,as_of=end)
                point["groups"][name]={"net":str(net) if net is not None else None,
                    "observed_cumulative_net":str(result["cumulative_net"]) if closed and seen_groups[name] else None,
                    "cumulative_complete":False,"group_observation_status":group_status,
                    "observed_group_trades":sum(int(b[3]) for b in group) if closed else None,
                    "trend":{k:(str(v) if isinstance(v,Decimal) else v) for k,v in result.items()
                             if k not in {"cumulative_net","cumulative_complete"}} if net is not None else None,
                    "trend_status":"UNVERIFIED" if net is not None else "UNKNOWN"}
            out.append(point)
            m+=MINUTE
        return out
    finally:
        db.close()


def configure(root, evidence_path):
    """Save a current-user DPAPI-protected key after explicit local entry."""
    import base64
    import getpass
    import warnings
    from money_flow_surface_agent_v1 import dpapi, atomic_json
    path = Path(evidence_path)
    if not path.is_absolute():
        raise ValueError("absolute evidence path required")
    load_evidence(path, clock.time())
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        key = getpass.getpass("Fugle research API key (hidden): ").strip()
    if not key:
        raise ValueError("empty key")
    protected = base64.b64encode(dpapi(key.encode())).decode("ascii")
    atomic_json(Path(root)/PROFILE, {"evidence_path":str(path), "protected":protected})


def open_collector(root):
    import base64
    from money_flow_surface_agent_v1 import dpapi
    cfg = json.loads((Path(root)/PROFILE).read_text(encoding="utf-8"))
    if set(cfg) != {"evidence_path","protected"}:
        raise ValueError("invalid collector profile")
    key = dpapi(base64.b64decode(cfg["protected"],validate=True),decrypt=True).decode()
    provider = FuglePages(cfg["evidence_path"], (Path(root)/"surface-budget.sqlite").resolve(), key)
    try:
        collector = SurfaceCollector(Path(root)/"research.sqlite")
    except BaseException:
        provider.close()
        raise
    return collector, provider

