"""Issue 95: synthetic fixtures and mocked HTTP only."""
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from datetime import datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo
from money_flow_v1 import Coverage, Ledger, Trade, ResearchStore, Trend, totals
import money_flow_fugle_probe_v1 as probe

T=datetime(2026,12,16,9,0,tzinfo=ZoneInfo("Asia/Taipei"))
M=timedelta(minutes=1)

def proof(t=T,observed=None,count=0,shares=0,symbol="2330"):
    return Coverage(symbol,t,observed or t+M,count,shares,"synthetic-independent-reconciliation")

def value(t,n,gross=None):
    gross=D(abs(n) if gross is None else gross)
    return {"net":D(n),"gross":gross,"coverage":proof(t)}

class CompletenessTests(unittest.TestCase):
    def test_early_and_wrong_identity(self):
        with self.assertRaises(ValueError): proof(observed=T)
        for wrong in (proof(symbol="6166"),proof(T+M)):
            with self.assertRaises(ValueError): Ledger().minute("2330",T,T+2*M,wrong)

    def test_delayed_and_mismatch(self):
        l=Ledger()
        p=proof(observed=T+3*M,count=1,shares=1000)
        self.assertEqual(l.minute("2330",T,T+2*M,p)["status"],"missing")
        self.assertEqual(l.minute("2330",T,T+3*M,p)["status"],"incomplete")
        l.add(Trade("2330","1",T,T+2*M,D(10),1000,"buy"))
        self.assertEqual(l.minute("2330",T,T+3*M,p)["status"],"complete")

    def test_store_proof_restart_and_reconciliation(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"s.sqlite"
            s=ResearchStore(path)
            s.cover(proof(observed=T+3*M))
            self.assertNotEqual(s.snapshot("2330",T,T+2*M)["status"],"complete")
            s.close()
            s=ResearchStore(path)
            self.assertEqual(s.snapshot("2330",T,T+3*M)["status"],"complete")
            s.cover(proof(observed=T+4*M,count=1,shares=10))
            self.assertEqual(s.snapshot("2330",T,T+4*M)["status"],"incomplete")
            s.close()

    def test_zero_is_not_missing(self):
        l=Ledger()
        z=totals(l.minute("2330",T,T+M,proof()))
        self.assertEqual(z["net"],0)
        self.assertIsNone(z["intensity"])
        self.assertIsNone(totals(l.minute("2330",T,T+M,None)))
        self.assertEqual(l.minute("2330",T,T,proof())["status"],"open")

class TrendTests(unittest.TestCase):
    def test_window_denominator_includes_unknown(self):
        e=Trend()
        for i in range(5):
            r=e.push(T+i*M,value(T+i*M,10,100 if i<4 else 600))
        self.assertEqual(r["interval_net"],50)
        self.assertEqual(r["intensity"],D("0.05"))

    def test_no_unfinished_or_unavailable(self):
        e=Trend()
        with self.assertRaises(ValueError): e.push(T,value(T,1),as_of=T)
        v=value(T,1)
        v["coverage"]=proof(observed=T+3*M)
        with self.assertRaises(ValueError): e.push(T,v)
        with self.assertRaises(ValueError): e.push(T,{"net":D(1),"gross":D(1)})

    def test_recovery_after_missing_and_gap(self):
        e=Trend()
        for i in range(10):
            e.push(T+i*M,value(T+i*M,10))
        self.assertEqual(e.push(T+10*M,None)["state"],"missing")
        for i in range(11,21):
            r=e.push(T+i*M,value(T+i*M,10))
        self.assertTrue(r["trend_complete"])
        self.assertFalse(r["cumulative_complete"])
        r=e.push(T+22*M,value(T+22*M,10))
        self.assertFalse(r["trend_complete"])

    def test_directional_strength_and_noise(self):
        for sign in (-1,1):
            for next_value,state in ((200,"acceleration"),(50,"deceleration"),
                                     (100,"persistent"),(0,"pause"),(-200,"reversal")):
                e=Trend()
                for i,n in enumerate([100]*5+[next_value]*5):
                    r=e.push(T+i*M,value(T+i*M,n*sign))
                self.assertEqual(r["state"],state)
            e=Trend()
            for i,n in enumerate([100]*9+[-1]):
                r=e.push(T+i*M,value(T+i*M,n*sign))
            self.assertNotEqual(r["state"],"reversal")

def row(serial=1,price=100,size=2):
    return {"serial":serial,"time":int(T.timestamp()*1_000_000)+serial,
            "price":price,"size":size,"bid":99,"ask":100,"volume":size}

class Response(io.BytesIO):
    def __init__(self,rows):
        super().__init__(json.dumps({"symbol":"2330","date":"2026-12-16","data":rows}).encode())
    def __enter__(self): return self
    def __exit__(self,*args): self.close()


def args(path,max_requests):
    path=Path(path)
    evidence=path.parent/"evidence.json"
    if not evidence.exists():
        evidence.write_text(json.dumps({"reference":"synthetic-only","endpoint":"stock/intraday/trades",
            "account_scope":"fixture","scope_verified":True,"quota_reference":"fixture","peak_reference":"fixture","account_rpm":100,"production_peak_rpm":10,
            "reserve_rpm":10,"total_research_requests":10,"shares_per_unit":1000,
            "verified_at":"2026-12-15T00:00:00+00:00","expires_at":"2026-12-18T00:00:00+00:00"}))
    return SimpleNamespace(execute=True,quota_evidence=str(evidence),budget_db=str(path.parent/"budget.sqlite"),
        max_requests=max_requests,max_seconds=120,expected_date="2026-12-16",
        symbol="2330",checkpoint=str(path))

class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.clock=[datetime(2026,12,16,10,0,tzinfo=ZoneInfo("UTC")).timestamp()]
        def advance(n): self.clock[0]+=n
        self.clock_patch=patch.object(probe.time,"time",side_effect=lambda:self.clock[0])
        self.sleep_patch=patch.object(probe.time,"sleep",side_effect=advance)
        self.clock_patch.start()
        self.sleep_patch.start()
        self.addCleanup(self.clock_patch.stop)
        self.addCleanup(self.sleep_patch.stop)

    def test_short_page_resume_and_totals(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"FUGLE_API_KEY":"synthetic"}), \
             patch.object(probe.urllib.request,"urlopen",side_effect=[Response([row()]),Response([])]) as http:
            p=Path(d)/"cursor.json"
            a=probe.run(args(p,1))
            self.assertEqual(a["offset"],1)
            self.assertFalse(a["pagination_exhausted"])
            b=probe.run(args(p,2))
            self.assertTrue(b["pagination_exhausted"])
            self.assertEqual(b["shares"],2000)
            self.assertEqual(D(b["amount"]),200000)
            self.assertEqual(b["sides"]["buy"]["count"],1)
            self.assertEqual(D(b["volume_difference_shares"]),0)
            self.assertIn("offset=1",http.call_args.args[0].full_url)

    def test_unknown_and_correction_rejected(self):
        s=probe.initial("2330","2026-12-16",1000)
        r=row()
        r.pop("ask")
        s=probe.consume(s,[r])
        self.assertEqual(s["sides"]["unknown"]["shares"],2000)
        with self.assertRaises(ValueError): probe.consume(s,[row(price=101)])

    def test_429_stops_and_budget_persists(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"FUGLE_API_KEY":"synthetic"}), \
             patch.object(probe.urllib.request,"urlopen",side_effect=urllib.error.HTTPError(
                 "https://example.invalid",429,"limited",{},None)) as http:
            p=Path(d)/"cursor.json"
            r=probe.run(args(p,3))
            self.assertEqual(r["status"],"http_429")
            self.assertEqual(json.loads(p.read_text())["requests"],1)
            self.assertEqual(http.call_count,1)

    def test_gate_before_network(self):
        with tempfile.TemporaryDirectory() as d:
            a=args(Path(d)/"cursor.json",1)
            p=Path(a.quota_evidence)
            e=json.loads(p.read_text())
            e["production_peak_rpm"]=95
            p.write_text(json.dumps(e))
            with patch.object(probe.urllib.request,"urlopen") as http:
                with self.assertRaises(ValueError): probe.run(a)
                http.assert_not_called()
