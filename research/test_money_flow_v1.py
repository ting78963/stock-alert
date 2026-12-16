"""Offline synthetic tests; no external requests."""
import unittest
import tempfile
from pathlib import Path
from datetime import datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo
from money_flow_v1 import CUTS, Trade, Ledger, ResearchStore, Trend as CoreTrend, Coverage, side_of, totals, compact

T = datetime(2026,12,16,9,0,tzinfo=ZoneInfo("Asia/Taipei"))
M = timedelta(minutes=1)
def trade(price="100", shares=1000, side="buy", serial="1", observed=None, revision=0):
    return Trade("2330",serial,T+timedelta(seconds=10),observed or T+M,
                 D(price),shares,side,revision)
def value(n):
    return {"net":D(n),"gross":D(abs(n)),"intensity":D(1 if n>0 else -1) if n else None}

def proof(symbol="2330", minute=T, observed=T+M, count=1, shares=1000):
    return Coverage(symbol,minute,observed,count,shares,"synthetic-independent-fixture")

class Trend(CoreTrend):
    def push(self,minute,v):
        if v is not None:
            v=dict(v,coverage=proof(minute=minute,observed=minute+M))
        return super().push(minute,v)


class MoneyFlowTests(unittest.TestCase):
    def test_boundaries(self):
        from bisect import bisect_right
        self.assertEqual(len(CUTS),15)
        for i,c in enumerate(CUTS):
            self.assertEqual(bisect_right(CUTS,D(c)-D("0.01")),i)
            self.assertEqual(bisect_right(CUTS,D(c)),i+1)
    def test_quotes(self):
        for p,b,a,s in [(101,100,101,"buy"),(100,100,101,"sell"),
                        (100.5,100,101,"unknown"),(100,100,100,"unknown"),
                        (100,None,101,"unknown")]:
            self.assertEqual(side_of(p,b,a),s)
    def test_zero_missing_open(self):
        l=Ledger()
        zero=l.minute("2330",T,T+M,proof(count=0,shares=0))
        self.assertEqual(zero["status"],"complete")
        self.assertIsNone(totals(zero)["intensity"])
        self.assertEqual(totals(zero)["net"],0)
        self.assertIsNone(totals(l.minute("2330",T,T+M,None)))
        self.assertEqual(l.minute("2330",T,T,proof())["status"],"open")
    def test_dedup_and_conflict(self):
        l=Ledger()
        self.assertTrue(l.add(trade()))
        self.assertFalse(l.add(trade()))
        with self.assertRaises(ValueError): l.add(trade(shares=2))
    def test_causal_correction(self):
        l=Ledger()
        l.add(trade())
        old=compact(l.minute("2330",T,T+M,proof()))
        l.add(trade(shares=2000,observed=T+3*M,revision=1))
        self.assertEqual(old,compact(l.minute("2330",T,T+M,proof())))
        self.assertEqual(totals(l.minute("2330",T,T+3*M,proof(shares=2000)))["net"],200000)
    def test_unknown_not_sell(self):
        l=Ledger()
        l.add(trade(side="unknown"))
        v=totals(l.minute("2330",T,T+M,proof()))
        self.assertEqual(v["net"],0)
        self.assertEqual(v["unknown"],100000)
        self.assertEqual(v["intensity"],0)
    def test_store_restart_matches(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"research.sqlite"
            store=ResearchStore(path)
            l=Ledger()
            for t in (trade(),trade(shares=2000,observed=T+3*M,revision=1)):
                store.save(t)
                l.add(t)
            store.cover(proof())
            store.cover(proof(observed=T+3*M,shares=2000))
            store.checkpoint("2330",T,T+M)
            store.close()
            store=ResearchStore(path)
            for cutoff in (T+M,T+3*M):
                self.assertEqual(compact(store.snapshot("2330",T,cutoff)),
                                 compact(l.minute("2330",T,cutoff,proof(observed=T+3*M,shares=2000) if cutoff==T+3*M else proof())))
            self.assertFalse(store.save(trade()))
            store.close()
    def test_future_not_visible(self):
        l=Ledger()
        l.add(trade(observed=T+4*M))
        self.assertEqual(l.minute("2330",T,T+M,proof())["status"],"incomplete")
    def test_single_negative_not_reversal(self):
        e=Trend()
        for i,n in enumerate([100]*9+[-1]):
            r=e.push(T+i*M,value(n))
        self.assertNotEqual(r["state"],"reversal")
    def test_symmetric_reversal(self):
        for direction in (1,-1):
            e=Trend()
            for i,n in enumerate([100*direction]*5+[-200*direction]*5):
                r=e.push(T+i*M,value(n))
            self.assertEqual(r["state"],"reversal")
    def test_missing_pauses_and_breaks_window(self):
        e=Trend()
        e.push(T,value(10))
        self.assertEqual(e.push(T+M,None)["state"],"missing")
        for i in range(2,11):
            r=e.push(T+i*M,value(10))
        self.assertEqual(r["state"],"warming")
        self.assertTrue(r["complete"])
        self.assertFalse(r["trend_complete"])
    def test_order(self):
        e=Trend()
        e.push(T,value(1))
        with self.assertRaises(ValueError): e.push(T,value(2))
    def test_probe_default_no_network(self):
        from money_flow_fugle_probe_v1 import run
        from types import SimpleNamespace
        self.assertEqual(run(SimpleNamespace(execute=False))["requests"],0)

if __name__ == "__main__":
    unittest.main()
