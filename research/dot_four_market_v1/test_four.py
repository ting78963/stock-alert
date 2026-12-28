"""Synthetic offline tests. No market data requests."""
import sys
import json
import tempfile
import unittest
from pathlib import Path
from datetime import date, timedelta
sys.path.insert(0,str(Path(__file__).resolve().parent))
from policy_close_v2 import CloseMarket as FourMarket
from engine import ACCOUNTS, CAPITAL, at, digest, brief_view, affordable, fee, known_bars
from run_four import simulate

def sessions(n=10):
    d=date(2026,12,1); out=[]
    while len(out)<n:
        if d.weekday()<5:out.append(d.isoformat())
        d+=timedelta(days=1)
    return out

def fixture():
    days=sessions(); bars=[]
    d=date(2026,11,30)
    past=[]
    while len(past)<110:
        if d.weekday()<5:past.append(d.isoformat())
        d-=timedelta(days=1)
    for sym in [str(1000+i) for i in range(6)]:
        for i,day in enumerate(reversed(past)):
            bars.append(dict(symbol=sym,day=day,close=100+i/100,
                available_at=at(day,"14:00:00"),source_ref="synthetic"))
    signals=[]; proofs=[]
    for i in range(6):
        sym=str(1000+i); sid="s"+sym; day=days[0]
        signals.append(dict(id=sid,symbol=sym,day=day,received_at=at(day,f"09:0{i}:00"),
            signal_at=at(day,"09:00:00"),published_at=at(day,"09:00:00"),
            price_cents=10120,gain_pct=1.2,name="synthetic"))
        proofs.append(dict(symbol=sym,day=day,phase="D0",signal_id=sid,action="BUY",
            market_at=at(day,f"09:0{i}:30"),available_at=at(day,f"09:0{i}:31"),
            price=101.2,lot_type="ODD",executable_shares=1000,limit_locked=False,
            halted=False,source_ref="synthetic"))
        for day in days[7:9]:
            proofs.append(dict(symbol=sym,day=day,phase="OPEN",action="SELL",
                market_at=at(day,"09:00:00"),available_at=at(day,"09:00:01"),
                price=105,lot_type="ODD",executable_shares=1000,
                limit_locked=day==days[7],halted=False,source_ref="synthetic"))
    payload={"trend":{"waterline":{"target":0}}}
    briefs={days[0]:dict(day=days[0],published_at=at(days[0],"08:50:00"),
        available_at=at(days[0],"08:51:00"),generated_at=at(days[0],"08:49:00"),version="synthetic-v1",source_ref="synthetic",payload=payload,sha256=digest(payload))}
    return days,bars,signals,proofs,briefs

class FourTests(unittest.TestCase):
    def test_cost_and_odd(self):
        q=affordable(5_000_000,10120)
        self.assertNotEqual(q%1000,0)
        self.assertLessEqual(q*10120+fee(q*10120,"BUY"),5_000_000)
        self.assertGreater((q+1)*10120+fee((q+1)*10120,"BUY"),5_000_000)
        self.assertEqual(affordable(0,100),0)
    def test_brief_cutoff_and_hash(self):
        days,b,s,p,briefs=fixture(); e=briefs[days[0]]
        self.assertIsNotNone(brief_view(e,days[0],at(days[0],"08:59:00")))
        self.assertIsNone(brief_view({**e,"sha256":"bad"},days[0],at(days[0],"08:59:00")))
        self.assertIsNone(brief_view({**e,"available_at":at(days[0],"09:01:00")},days[0],at(days[0],"08:59:00")))
    def test_four_isolation_rotation_and_retry(self):
        days,bars,signals,proofs,briefs=fixture()
        with tempfile.TemporaryDirectory() as d:
            m=FourMarket(Path(d)/"test.db",days)
            try:
                res=simulate(m,signals,bars,[],briefs,proofs)
                self.assertEqual(res["metrics"]["B2"]["fills"],0)
                self.assertEqual(res["metrics"]["B1"]["fills"],10)
                self.assertEqual(m.state("B1")["positions"],{})
                self.assertEqual(m.state("A2")["cash_cents"],CAPITAL)
                self.assertEqual(m.state("B2")["cash_cents"],CAPITAL)
                buys=[x for x in res["details"]["B1"] if x["action"]=="BUY" and x["status"]=="SIMULATED_FILL"]
                self.assertEqual(len(buys),5)
                for x in buys:
                    r=x["result"]
                    self.assertLessEqual(r["price_cents"]*r["shares"]+r["cost_cents"],5_000_000)
                sells=[x for x in res["details"]["B1"] if x["action"]=="SELL"]
                self.assertTrue(any(json.loads(r[0])["status"]=="PENDING" for r in m.db.execute(
                    "SELECT payload FROM dot_journal WHERE account='B1' AND kind='execution_attempt'")))
                self.assertTrue(any(x["status"]=="SIMULATED_FILL" for x in sells))
                self.assertEqual(res["metrics"]["B1"]["decision_statuses"]["NO_TRADE"]>0,True)
                with self.assertRaises(Exception):
                    m.db.execute("UPDATE paper_decisions SET shares=1")
            finally:m.close()
    def test_future_rows_do_not_change_features(self):
        days,bars,signals,proofs,briefs=fixture()
        t=at(days[0],"09:00:00")
        before=known_bars(bars,"1000",days[0],t)
        future=dict(symbol="1000",day=days[1],close=999999,available_at=at(days[1],"14:00:00"),source_ref="synthetic")
        self.assertEqual(before,known_bars(bars+[future],"1000",days[0],t))
    def test_add_does_not_reset_age_or_exceed_cap(self):
        days,bars,signals,proofs,briefs=fixture()
        m=FourMarket(":memory:",days)
        try:
            a="B1"; sym="1000"; t=at(days[0],"09:00:00")
            m.plan_entry(a,signals[0],at(days[0],"09:00:01"),known_bars(bars,sym,days[0],t))
            p=proofs[0]
            self.assertEqual(m.execute(a,sym,p["available_at"],p),"SIMULATED_FILL")
            initial=m.meta[a][sym]["day"]
            ident="add"; when=at(days[1],"08:59:00")
            m.record(a,ident,when,sym,"BUY",0,"synthetic add",{})
            m.pending[a][sym]=dict(id=ident,action="BUY",budget=5_000_000,day=days[1],decision_at=when)
            q={**p,"market_at":at(days[1],"09:00:00"),"available_at":at(days[1],"09:00:01")}
            self.assertEqual(m.execute(a,sym,q["available_at"],q),"SIMULATED_FILL")
            self.assertEqual(m.meta[a][sym]["day"],initial)
            self.assertLessEqual(m.meta[a][sym]["spent"],10_000_000)
        finally:m.close()
    def test_market_defense_and_cash_guard(self):
        days,bars,signals,proofs,briefs=fixture()
        m=FourMarket(":memory:",days)
        try:
            a="B1";sym="1000";t=at(days[0],"09:00:01")
            m.plan_entry(a,signals[0],t,known_bars(bars,sym,days[0],t))
            p=proofs[0];m.execute(a,sym,p["available_at"],p)
            index=[dict(day=b["day"],close=200-i,available_at=b["available_at"],source_ref="synthetic")
                   for i,b in enumerate(bars[:110])]
            m.manage(a,days[1],at(days[1],"13:00:00"),bars,index)
            self.assertEqual(m.pending[a][sym]["action"],"SELL")
            self.assertLess(m.pending[a][sym]["qty"],m.state(a)["positions"][sym])
        finally:m.close()
    def test_cumulative_cap_and_cash(self):
        days,bars,signals,proofs,briefs=fixture()
        m=FourMarket(":memory:",days)
        try:
            a="B1";sym="1000";p=proofs[0]
            m.plan_entry(a,signals[0],at(days[0],"09:00:01"),known_bars(bars,sym,days[0],at(days[0],"09:00:01")))
            self.assertEqual(m.execute(a,sym,p["available_at"],p),"SIMULATED_FILL")
            for j in range(2):
                ident="extra"+str(j);t=at(days[j+1],"08:59:00")
                m.record(a,ident,t,sym,"BUY",0,"oversized test",{})
                m.pending[a][sym]=dict(id=ident,action="BUY",budget=CAPITAL,day=days[j+1],decision_at=t)
                q={**p,"market_at":at(days[j+1],"09:00:00"),"available_at":at(days[j+1],"09:00:01"),"executable_shares":1000000}
                m.execute(a,sym,q["available_at"],q)
            self.assertLessEqual(m.meta[a][sym]["spent"],10_000_000)
            self.assertGreaterEqual(m.state(a)["cash_cents"],0)
        finally:m.close()
    def test_learning_is_account_local_and_carries_forward(self):
        days,_,_,_,_=fixture()
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"prior.db"
            m=FourMarket(path,days[:3])
            m.learn["A1"].update(closed=3,net=-1000)
            m.next_round("A1",at(days[2],"23:59:59"))
            m.db.execute("INSERT INTO dot_marks VALUES (?,?,?)",("A1",days[2],"{}"))
            m.close()
            nxt=FourMarket(":memory:",days[3:])
            try:
                nxt.import_learning(path)
                self.assertEqual(nxt.learn["A1"]["variant"],"defensive")
                self.assertEqual(nxt.learn["A2"]["variant"],"initial")
                self.assertEqual(nxt.learn["A1"]["budget"],4_000_000)
            finally:nxt.close()
    def test_future_replay_invariance(self):
        days,bars,signals,proofs,briefs=fixture()
        future=dict(symbol="1000",day=days[2],close=999999,
                    available_at=at(days[2],"14:00:00"),source_ref="future")
        def first(extra):
            m=FourMarket(":memory:",days)
            try:
                simulate(m,signals,bars+extra,[],briefs,proofs)
                return [tuple(r) for r in m.db.execute(
                    "SELECT account,id,action,intent FROM paper_decisions WHERE at<? ORDER BY account,id",
                    (at(days[1],"00:00:00"),))]
            finally:m.close()
        self.assertEqual(first([]),first([future]))
if __name__=="__main__":unittest.main()

