"""Single-host research-only durable request budget. Never stores credentials."""
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

ENDPOINT="stock/intraday/trades"


def safe_headroom(account_rpm, production_peak_rpm, reserve_rpm, scope_verified):
    """Zero allocatable until the same rate group and measured peak are verified."""
    if not scope_verified or any(type(x) is not int for x in
                                 (account_rpm,production_peak_rpm,reserve_rpm)):
        return 0
    if account_rpm<=0 or production_peak_rpm<0 or reserve_rpm<=0:
        return 0
    return max(0,account_rpm-production_peak_rpm-reserve_rpm)


def load_evidence(path, now):
    if not path:
        raise ValueError("verified evidence file required")
    e=json.loads(Path(path).read_text(encoding="utf-8"))
    required=("reference","endpoint","account_scope","account_rpm","production_peak_rpm",
              "reserve_rpm","total_research_requests","verified_at","expires_at","shares_per_unit",
              "scope_verified","quota_reference","peak_reference")
    if any(k not in e for k in required) or not all(isinstance(e[k],str) and e[k].strip()
            for k in ("reference","endpoint","account_scope")):
        raise ValueError("incomplete evidence")
    if (e["scope_verified"] is not True or not all(isinstance(e[k],str) and e[k].strip()
            for k in ("quota_reference","peak_reference"))):
        raise ValueError("rate group and peak evidence required")
    if e["endpoint"]!=ENDPOINT:
        raise ValueError("wrong endpoint")
    for k in ("account_rpm","production_peak_rpm","reserve_rpm","total_research_requests","shares_per_unit"):
        if type(e[k]) is not int or e[k]<0:
            raise ValueError("invalid evidence quantity")
    if min(e["reserve_rpm"],e["total_research_requests"],e["shares_per_unit"])<1:
        raise ValueError("invalid reserve or budget")
    if not safe_headroom(e["account_rpm"],e["production_peak_rpm"],e["reserve_rpm"],e["scope_verified"]):
        raise ValueError("no verified headroom")
    def stamp(s):
        d=datetime.fromisoformat(s.replace("Z","+00:00"))
        if d.utcoffset() is None: raise ValueError("timezone required")
        return d.timestamp()
    if not stamp(e["verified_at"])<=now<stamp(e["expires_at"]):
        raise ValueError("evidence not currently valid")
    return e


class Budget:
    """All processes must use the same durable local path and evidence file.

    Reservations precede I/O; a crash consumes the reservation. No auto reset.
    SQLite serializes reservations. This does not meter production traffic.
    """
    def __init__(self,path,evidence):
        p=Path(path)
        if not p.is_absolute() or not p.parent.is_dir():
            raise ValueError("absolute persistent budget path required")
        self.e=evidence
        self.fingerprint=hashlib.sha256(json.dumps(evidence,sort_keys=True).encode()).hexdigest()
        # A separate SQLite lock survives concurrent processes and is released
        # by the OS on crash. Every probe using this budget must share this path.
        self.lease=sqlite3.connect(str(p)+".lease.sqlite",timeout=0,isolation_level=None)
        try:
            self.lease.execute("BEGIN EXCLUSIVE")
        except sqlite3.Error:
            self.lease.close()
            raise ValueError("research budget already in use") from None
        self.db=sqlite3.connect(str(p),timeout=5,isolation_level=None)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS budget (
            id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL,
            last_clock REAL NOT NULL, next_at REAL NOT NULL, used INTEGER NOT NULL,
            blocked_until REAL NOT NULL)""")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("INSERT OR IGNORE INTO budget VALUES (1,?,0,0,0,0)",(self.fingerprint,))
            if self.db.execute("SELECT fingerprint FROM budget WHERE id=1").fetchone()[0]!=self.fingerprint:
                raise ValueError("budget evidence changed; explicit operator review required")
            self.db.commit()
        except BaseException:
            self.db.rollback()
            self.db.close()
            self.lease.close()
            raise

    def reserve(self,now):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            last,nxt,used,blocked=self.db.execute(
                "SELECT last_clock,next_at,used,blocked_until FROM budget WHERE id=1").fetchone()
            if now<last:
                raise ValueError("clock moved backwards")
            if used>=self.e["total_research_requests"]:
                self.db.commit()
                return "exhausted",0
            wait=max(nxt,blocked)-now
            if wait>0:
                self.db.commit()
                return "cooldown",wait
            spare=self.e["account_rpm"]-self.e["production_peak_rpm"]-self.e["reserve_rpm"]
            self.db.execute("UPDATE budget SET last_clock=?,next_at=?,used=used+1 WHERE id=1",
                            (now,now+60/spare))
            self.db.commit()
            return "reserved",0
        except BaseException:
            self.db.rollback()
            raise

    def backoff(self,now,seconds=60):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("UPDATE budget SET blocked_until=MAX(blocked_until,?),last_clock=MAX(last_clock,?) WHERE id=1",
                            (now+max(60,seconds),now))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def close(self):
        self.db.close()
        self.lease.close()
