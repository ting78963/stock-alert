"""Independent causal money-flow research. No production imports or network I/O."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from bisect import bisect_right
from collections import defaultdict
import json

# TWD, left-closed/right-open. Amount is price times shares.
CUTS = tuple(x * 10000 for x in (10,20,25,35,40,50,60,70,80,100,120,150,200,250,400))
SIDES = ("buy", "sell", "unknown")


def side_of(price, bid=None, ask=None):
    """Quote-based estimate; ambiguous or missing quotes remain unknown."""
    if bid is None or ask is None:
        return "unknown"
    p, b, a = map(lambda x: Decimal(str(x)), (price, bid, ask))
    if not all(x.is_finite() and x > 0 for x in (p,b,a)) or b >= a:
        return "unknown"
    return "buy" if p >= a else "sell" if p <= b else "unknown"


@dataclass(frozen=True)
class Trade:
    symbol: str
    serial: str
    traded_at: datetime
    observed_at: datetime
    price: Decimal
    shares: int
    side: str
    revision: int = 0

    def __post_init__(self):
        if (not self.symbol or not self.serial or self.traded_at.utcoffset() is None
            or self.observed_at.utcoffset() is None or self.observed_at < self.traded_at
            or not self.price.is_finite() or self.price <= 0 or self.shares <= 0
            or self.side not in SIDES or self.revision < 0):
            raise ValueError("invalid trade")

    @property
    def key(self):
        from zoneinfo import ZoneInfo
        return self.symbol, self.traded_at.astimezone(ZoneInfo("Asia/Taipei")).date(), self.serial

    @property
    def amount(self):
        return self.price * self.shares


class Ledger:
    """Versioned observations. Corrections are visible only at their observation time."""
    def __init__(self):
        self.versions = defaultdict(list)

    def add(self, trade):
        versions = self.versions[trade.key]
        for old in versions:
            if old.revision == trade.revision:
                if (old.traded_at, old.price, old.shares, old.side) != (
                    trade.traded_at, trade.price, trade.shares, trade.side):
                    raise ValueError("conflicting revision")
                return False
        if versions and (trade.revision <= max(v.revision for v in versions)
                         or trade.observed_at < max(v.observed_at for v in versions)):
            raise ValueError("out-of-order correction")
        versions.append(trade)
        return True

    def visible(self, symbol, cutoff):
        if cutoff.utcoffset() is None:
            raise ValueError("timezone required")
        for (sym, _, _), versions in self.versions.items():
            if sym != symbol:
                continue
            known = [v for v in versions if v.observed_at <= cutoff]
            if known:
                v = max(known, key=lambda x: x.revision)
                if v.traded_at <= cutoff:
                    yield v

    def minute(self, symbol, minute, cutoff, coverage):
        """coverage is an as-of verified complete-minute marker, or None."""
        if minute.second or minute.microsecond or minute.utcoffset() is None:
            raise ValueError("minute must be aware and aligned")
        from datetime import timedelta
        end = minute + timedelta(minutes=1)
        if end > cutoff:
            return {"status":"open", "bins":{}}
        if coverage is None or coverage > cutoff:
            return {"status":"missing", "bins":{}}
        bins = {}
        for t in self.visible(symbol, cutoff):
            if minute <= t.traded_at < end:
                k = (bisect_right(CUTS, t.amount), t.side)
                a = bins.setdefault(k, [Decimal(0), 0, 0])
                a[0] += t.amount
                a[1] += 1
                a[2] += t.shares
        return {"status":"complete", "bins":bins}


def compact(minute):
    """Sparse representation; amount remains decimal text for exact round trips."""
    return json.dumps({"status":minute["status"], "bins":[
        [i,s,str(v[0]),v[1],v[2]] for (i,s),v in sorted(minute["bins"].items())
    ]}, separators=(",", ":"))


def totals(minute, selected=range(16)):
    if minute["status"] != "complete":
        return None
    selected = set(selected)
    sums = {s: Decimal(0) for s in SIDES}
    for (i,s),(amount,_,_) in minute["bins"].items():
        if i in selected:
            sums[s] += amount
    gross = sum(sums.values())
    net = sums["buy"] - sums["sell"]
    return {"net":net, "gross":gross, "intensity":net/gross if gross else None,
            "unknown":sums["unknown"]}


class Trend:
    """Causal five-minute signed-flow summaries. Thresholds are research parameters."""
    def __init__(self, pause_ratio=Decimal("0.25")):
        self.pause_ratio = pause_ratio
        self.minutes = []

    def push(self, minute, value):
        if self.minutes and minute <= self.minutes[-1][0]:
            raise ValueError("minutes must be strictly increasing")
        self.minutes.append((minute, value))
        valid = [v for _,v in self.minutes if v is not None]
        net = sum((v["net"] for v in valid), Decimal(0))
        if value is None:
            return {"state":"missing", "cumulative_net":net, "interval_net":None,
                    "intensity":None, "complete":False}
        # Do not bridge missing minutes when classifying a trend.
        tail = []
        for _,v in reversed(self.minutes):
            if v is None:
                break
            tail.append(v["net"])
            if len(tail) == 10:
                break
        tail.reverse()
        recent = sum(tail[-5:], Decimal(0))
        prior = sum(tail[-10:-5], Decimal(0)) if len(tail) >= 10 else None
        sign = lambda x: (x > 0) - (x < 0)
        state = "warming"
        if prior is not None:
            if prior and abs(recent) <= abs(prior)*self.pause_ratio:
                state = "pause"
            elif prior and sign(recent) != sign(prior) and recent:
                # Two adjacent nonzero minutes must support reversal.
                state = ("reversal" if all(sign(x)==sign(recent) for x in tail[-2:])
                         else "unconfirmed")
            elif not prior and recent:
                state = "restart"
            elif recent and sign(recent)==sign(prior):
                state = ("acceleration" if abs(recent)>abs(prior) else
                         "deceleration" if abs(recent)<abs(prior) else "persistent")
            else:
                state = "flat"
        return {"state":state, "cumulative_net":net, "interval_net":recent,
                "intensity":value["intensity"], "complete":len(valid)==len(self.minutes)}

class ResearchStore:
    """Private research SQLite only. Caller supplies a separate path."""
    def __init__(self, path):
        import sqlite3
        self.db = sqlite3.connect(path)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS observations (
          symbol TEXT, day TEXT, serial TEXT, revision INTEGER, traded TEXT,
          observed TEXT, price TEXT, shares INTEGER, side TEXT,
          PRIMARY KEY(symbol,day,serial,revision));
        CREATE TABLE IF NOT EXISTS minute_coverage (
          symbol TEXT, minute TEXT, observed TEXT,
          PRIMARY KEY(symbol,minute));
        CREATE TABLE IF NOT EXISTS minute_results (
          symbol TEXT, minute TEXT, cutoff TEXT, payload TEXT,
          PRIMARY KEY(symbol,minute,cutoff));
        """)

    @staticmethod
    def stamp(t):
        from datetime import timezone
        if t.utcoffset() is None:
            raise ValueError("timezone required")
        return t.astimezone(timezone.utc).isoformat(timespec="microseconds")

    def save(self, trade):
        key = (trade.symbol, str(trade.traded_at.astimezone(__import__("zoneinfo").ZoneInfo("Asia/Taipei")).date()),
               trade.serial, trade.revision)
        values = (self.stamp(trade.traded_at), self.stamp(trade.observed_at),
                  str(trade.price), trade.shares, trade.side)
        with self.db:
            row = self.db.execute("SELECT traded,observed,price,shares,side FROM observations "
                                  "WHERE symbol=? AND day=? AND serial=? AND revision=?", key).fetchone()
            if row:
                if (row[0],row[2],row[3],row[4]) != (values[0],values[2],values[3],values[4]):
                    raise ValueError("conflicting revision")
                return False
            prev = self.db.execute("SELECT revision,observed FROM observations WHERE symbol=? AND day=? "
                                   "AND serial=? ORDER BY revision DESC LIMIT 1", key[:3]).fetchone()
            if prev and (key[3] <= prev[0] or values[1] < prev[1]):
                raise ValueError("out-of-order correction")
            self.db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?)", key+values)
        return True

    def cover(self, symbol, minute, observed):
        if minute.second or minute.microsecond:
            raise ValueError("unaligned minute")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO minute_coverage VALUES (?,?,?)",
                            (symbol,self.stamp(minute),self.stamp(observed)))

    def snapshot(self, symbol, minute, cutoff):
        from datetime import timedelta
        a, b, c = map(self.stamp, (minute, minute+timedelta(minutes=1), cutoff))
        if b > c:
            return {"status":"open","bins":{}}
        cov = self.db.execute("SELECT observed FROM minute_coverage WHERE symbol=? AND minute=?",
                              (symbol,a)).fetchone()
        if not cov or cov[0] > c:
            return {"status":"missing","bins":{}}
        rows = self.db.execute("""
          SELECT o.price,o.shares,o.side FROM observations o
          WHERE o.symbol=? AND o.traded>=? AND o.traded<? AND o.observed<=?
          AND NOT EXISTS (SELECT 1 FROM observations n WHERE n.symbol=o.symbol
           AND n.day=o.day AND n.serial=o.serial AND n.revision>o.revision AND n.observed<=?)
          """,(symbol,a,b,c,c))
        bins = {}
        for p,q,s in rows:
            amount = Decimal(p)*q
            v = bins.setdefault((bisect_right(CUTS,amount),s),[Decimal(0),0,0])
            v[0] += amount
            v[1] += 1
            v[2] += q
        return {"status":"complete","bins":bins}

    def checkpoint(self, symbol, minute, cutoff):
        result = self.snapshot(symbol,minute,cutoff)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO minute_results VALUES (?,?,?,?)",
                            (symbol,self.stamp(minute),self.stamp(cutoff),compact(result)))
        return result

    def close(self):
        self.db.close()
