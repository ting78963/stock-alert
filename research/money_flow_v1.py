"""Independent causal money-flow research. No production imports or network I/O."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from bisect import bisect_right
from collections import defaultdict
from zoneinfo import ZoneInfo
import json

TPE = ZoneInfo("Asia/Taipei")
CUTS = tuple(x * 10000 for x in (10,20,25,35,40,50,60,70,80,100,120,150,200,250,400))
SIDES = ("buy", "sell", "unknown")
MINUTE = timedelta(minutes=1)


def aware(t):
    return isinstance(t, datetime) and t.utcoffset() is not None


def aligned(t):
    return aware(t) and not t.second and not t.microsecond


def side_of(price, bid=None, ask=None):
    """Quote-based estimate, not exchange aggressor identity."""
    if bid is None or ask is None:
        return "unknown"
    p,b,a = map(lambda x: Decimal(str(x)), (price,bid,ask))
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
        if (not self.symbol or not self.serial or not aware(self.traded_at)
            or not aware(self.observed_at) or self.observed_at < self.traded_at
            or not self.price.is_finite() or self.price <= 0 or self.shares <= 0
            or self.side not in SIDES or self.revision < 0):
            raise ValueError("invalid trade")

    @property
    def key(self):
        return self.symbol, self.traded_at.astimezone(TPE).date(), self.serial

    @property
    def amount(self):
        return self.price * self.shares


@dataclass(frozen=True)
class Coverage:
    """Independent reconciliation evidence for one minute, observed after its end.

    Counts/shares must come from a verified source, never inferred from the
    same potentially truncated page. A zero requires affirmative evidence.
    """
    symbol: str
    minute: datetime
    observed_at: datetime
    expected_count: int
    expected_shares: int
    source: str

    def __post_init__(self):
        if (not self.symbol or not aligned(self.minute) or not aware(self.observed_at)
            or self.observed_at < self.minute + MINUTE or not self.source.strip()
            or self.expected_count < 0 or self.expected_shares < 0
            or (self.expected_count == 0) != (self.expected_shares == 0)):
            raise ValueError("invalid coverage proof")

    def check(self, symbol, minute, cutoff):
        if not aware(cutoff) or self.symbol != symbol or self.minute != minute:
            raise ValueError("coverage identity mismatch")
        return self.observed_at <= cutoff


class Ledger:
    def __init__(self):
        self.versions = defaultdict(list)

    def add(self, trade):
        versions = self.versions[trade.key]
        for old in versions:
            if old.revision == trade.revision:
                if (old.traded_at,old.price,old.shares,old.side) != (
                    trade.traded_at,trade.price,trade.shares,trade.side):
                    raise ValueError("conflicting revision")
                return False
        if versions and (trade.revision <= max(v.revision for v in versions)
                         or trade.observed_at < max(v.observed_at for v in versions)):
            raise ValueError("out-of-order correction")
        versions.append(trade)
        return True

    def visible(self, symbol, cutoff):
        if not aware(cutoff):
            raise ValueError("timezone required")
        for (sym,_,_), versions in self.versions.items():
            known = [v for v in versions if v.observed_at <= cutoff]
            if sym == symbol and known:
                v = max(known,key=lambda x:x.revision)
                if v.traded_at <= cutoff:
                    yield v

    def minute(self, symbol, minute, cutoff, coverage):
        if not aligned(minute) or not aware(cutoff):
            raise ValueError("aware aligned minute and cutoff required")
        if minute+MINUTE > cutoff:
            return {"status":"open","bins":{}}
        if coverage is None:
            return {"status":"missing","bins":{}}
        if not isinstance(coverage,Coverage):
            raise ValueError("explicit coverage proof required")
        if not coverage.check(symbol,minute,cutoff):
            return {"status":"missing","bins":{}}
        trades = [t for t in self.visible(symbol,cutoff) if minute <= t.traded_at < minute+MINUTE]
        if len(trades) != coverage.expected_count or sum(t.shares for t in trades) != coverage.expected_shares:
            return {"status":"incomplete","bins":{}}
        bins = {}
        for t in trades:
            k = (bisect_right(CUTS,t.amount),t.side)
            a = bins.setdefault(k,[Decimal(0),0,0])
            a[0] += t.amount
            a[1] += 1
            a[2] += t.shares
        return {"status":"complete","bins":bins,"coverage":coverage}


def compact(minute):
    return json.dumps({"status":minute["status"],"bins":[
        [i,s,str(v[0]),v[1],v[2]] for (i,s),v in sorted(minute["bins"].items())
    ]},separators=(",",":"))


def totals(minute, selected=range(16)):
    if minute["status"] != "complete":
        return None
    selected = set(selected)
    sums = {s:Decimal(0) for s in SIDES}
    for (i,s),(amount,_,_) in minute["bins"].items():
        if i in selected:
            sums[s] += amount
    gross = sum(sums.values())
    net = sums["buy"]-sums["sell"]
    return {"net":net,"gross":gross,"intensity":net/gross if gross else None,
            "unknown":sums["unknown"],"coverage":minute["coverage"]}


class Trend:
    """Two adjacent complete 5m windows; no confirmation across missing minutes."""
    def __init__(self,pause_ratio=Decimal("0.25")):
        self.pause_ratio = pause_ratio
        self.minutes = []
        self.symbol = None

    def push(self,minute,value,as_of=None):
        return self._push(minute,value,as_of,observed=False)

    def push_observed(self,minute,value,as_of=None):
        """Separate provisional engine for observed trades; never asserts Coverage."""
        return self._push(minute,value,as_of,observed=True)

    def _push(self,minute,value,as_of,*,observed):
        if not aligned(minute):
            raise ValueError("aligned minute required")
        as_of = as_of or minute+MINUTE
        if not aware(as_of) or as_of < minute+MINUTE:
            raise ValueError("unfinished minute")
        if self.minutes and minute <= self.minutes[-1][0]:
            raise ValueError("minutes must be strictly increasing")
        if value is not None:
            if observed:
                symbol=value.get("symbol")
                known=value.get("observed_at")
                if not symbol or not aware(known) or known > as_of or known < minute:
                    raise ValueError("observed minute required")
            else:
                proof = value.get("coverage")
                if not isinstance(proof,Coverage) or proof.minute != minute or proof.observed_at > as_of:
                    raise ValueError("verified available minute required")
                symbol=proof.symbol
            if self.symbol is not None and self.symbol != symbol:
                raise ValueError("mixed symbols")
            self.symbol = symbol
        if self.minutes and minute != self.minutes[-1][0]+MINUTE:
            self.minutes.append((minute-MINUTE,None))
        self.minutes.append((minute,value))
        tail = []
        expected = minute
        for t,v in reversed(self.minutes):
            if t != expected or v is None or len(tail)==10:
                break
            tail.append(v)
            expected -= MINUTE
        tail.reverse()
        recent = tail[-5:]
        net = sum((v["net"] for v in recent),Decimal(0)) if len(recent)==5 else None
        gross = sum((v["gross"] for v in recent),Decimal(0)) if len(recent)==5 else None
        prior = sum((v["net"] for v in tail[:5]),Decimal(0)) if len(tail)==10 else None
        sign = lambda x:(x>0)-(x<0)
        state = "missing" if value is None else "warming"
        if prior is not None:
            if prior and abs(net)<=abs(prior)*self.pause_ratio:
                state="pause"
            elif prior and net and sign(net)!=sign(prior):
                state="reversal" if all(sign(v["net"])==sign(net) for v in tail[-2:]) else "unconfirmed"
            elif not prior and net:
                state="restart"
            elif net and sign(net)==sign(prior):
                state=("acceleration" if abs(net)>abs(prior) else
                       "deceleration" if abs(net)<abs(prior) else "persistent")
            else:
                state="flat"
        return {"state":state,"interval_net":net,"intensity":net/gross if gross else None,
                "complete":len(tail)>=5,"trend_complete":len(tail)>=10,
                "cumulative_net":sum((v["net"] for _,v in self.minutes if v is not None),Decimal(0)),
                "cumulative_complete":all(v is not None for _,v in self.minutes)}


class ResearchStore:
    """Private research SQLite. Legacy unverified markers are never trusted."""
    def __init__(self,path):
        import sqlite3
        self.db=sqlite3.connect(path)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS observations (
          symbol TEXT, day TEXT, serial TEXT, revision INTEGER, traded TEXT,
          observed TEXT, price TEXT, shares INTEGER, side TEXT,
          PRIMARY KEY(symbol,day,serial,revision));
        CREATE TABLE IF NOT EXISTS minute_proofs (
          symbol TEXT, minute TEXT, observed TEXT, expected_count INTEGER,
          expected_shares INTEGER, source TEXT, PRIMARY KEY(symbol,minute,observed));
        CREATE TABLE IF NOT EXISTS minute_results (
          symbol TEXT, minute TEXT, cutoff TEXT, payload TEXT,
          PRIMARY KEY(symbol,minute,cutoff));
        """)

    @staticmethod
    def stamp(t):
        if not aware(t):
            raise ValueError("timezone required")
        return t.astimezone(timezone.utc).isoformat(timespec="microseconds")

    def save(self,trade):
        with self.db:
            return self._save(trade)

    def save_many(self,trades):
        with self.db:
            return sum(self._save(trade) for trade in trades)

    def _save(self,trade):
        key=(trade.symbol,str(trade.key[1]),trade.serial,trade.revision)
        values=(self.stamp(trade.traded_at),self.stamp(trade.observed_at),
                str(trade.price),trade.shares,trade.side)
        row=self.db.execute("SELECT traded,observed,price,shares,side FROM observations WHERE symbol=? AND day=? AND serial=? AND revision=?",key).fetchone()
        if row:
            if (row[0],row[2],row[3],row[4])!=(values[0],values[2],values[3],values[4]):
                raise ValueError("conflicting revision")
            return False
        prev=self.db.execute("SELECT revision,observed FROM observations WHERE symbol=? AND day=? AND serial=? ORDER BY revision DESC LIMIT 1",key[:3]).fetchone()
        if prev and (key[3]<=prev[0] or values[1]<prev[1]):
            raise ValueError("out-of-order correction")
        self.db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?)",key+values)
        return True

    def cover(self,proof):
        if not isinstance(proof,Coverage):
            raise ValueError("explicit coverage proof required")
        row=(proof.symbol,self.stamp(proof.minute),self.stamp(proof.observed_at),
             proof.expected_count,proof.expected_shares,proof.source)
        with self.db:
            old=self.db.execute("SELECT expected_count,expected_shares,source FROM minute_proofs WHERE symbol=? AND minute=? AND observed=?",row[:3]).fetchone()
            if old and old!=row[3:]:
                raise ValueError("conflicting coverage proof")
            self.db.execute("INSERT OR IGNORE INTO minute_proofs VALUES (?,?,?,?,?,?)",row)

    def snapshot(self,symbol,minute,cutoff):
        if not aligned(minute):
            raise ValueError("unaligned minute")
        a,b,c=map(self.stamp,(minute,minute+MINUTE,cutoff))
        if b>c:
            return {"status":"open","bins":{}}
        cov=self.db.execute("SELECT observed,expected_count,expected_shares,source FROM minute_proofs WHERE symbol=? AND minute=? AND observed<=? ORDER BY observed DESC LIMIT 1",(symbol,a,c)).fetchone()
        if not cov:
            return {"status":"missing","bins":{}}
        proof=Coverage(symbol,minute,datetime.fromisoformat(cov[0]),cov[1],cov[2],cov[3])
        rows=self.db.execute("""
          SELECT o.price,o.shares,o.side FROM observations o
          WHERE o.symbol=? AND o.traded>=? AND o.traded<? AND o.observed<=?
          AND NOT EXISTS (SELECT 1 FROM observations n WHERE n.symbol=o.symbol
            AND n.day=o.day AND n.serial=o.serial AND n.revision>o.revision AND n.observed<=?)
          """,(symbol,a,b,c,c))
        bins={}
        count=shares=0
        for p,q,s in rows:
            amount=Decimal(p)*q
            v=bins.setdefault((bisect_right(CUTS,amount),s),[Decimal(0),0,0])
            v[0]+=amount
            v[1]+=1
            v[2]+=q
            count+=1
            shares+=q
        if (count,shares)!=(proof.expected_count,proof.expected_shares):
            return {"status":"incomplete","bins":{}}
        return {"status":"complete","bins":bins,"coverage":proof}

    def checkpoint(self,symbol,minute,cutoff):
        result=self.snapshot(symbol,minute,cutoff)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO minute_results VALUES (?,?,?,?)",
                            (symbol,self.stamp(minute),self.stamp(cutoff),compact(result)))
        return result

    def close(self):
        self.db.close()


def reconcile_minute(symbol, minute, traded_shares, candle_symbol, candle_minute,
                     candle_volume, shares_per_unit, independent_count=None):
    """Independent candle endpoint can check volume, not trade count or identity.

    Never creates a Coverage proof from volume agreement alone.
    """
    if (symbol != candle_symbol or minute != candle_minute or not aligned(minute)
        or type(shares_per_unit) is not int or shares_per_unit <= 0
        or candle_volume is None or candle_volume < 0 or traded_shares < 0):
        return {"status":"invalid","count_verified":False}
    expected=Decimal(str(candle_volume))*shares_per_unit
    if not expected.is_finite() or expected != expected.to_integral_value():
        return {"status":"invalid","count_verified":False}
    match=expected==traded_shares
    return {"status":"volume_match_count_unverified" if match else "volume_mismatch",
            "expected_shares":int(expected),"count_verified":False,
            "independent_count_available":independent_count is not None}
