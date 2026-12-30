import tempfile
import unittest
from pathlib import Path
from datetime import date, timedelta
from engine import at
from industry_research_v1 import IndustryJournal
from industry_discovery_v1 import *
from forward import calendar_2026

class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.days=calendar_2026("2026-12-01")["days"][:16]
        self.now=at(self.days[0],"09:10:00")
        self.clock=lambda:self.now
        self.o=IndustryJournal(Path(self.tmp.name)/"o.db","OBJECTIVE","FORWARD",self.clock)
        self.a=IndustryJournal(Path(self.tmp.name)/"a.db","A2","FORWARD",self.clock)
        self.event=dict(id="e",version="1",kind="EVENT",source="dated:fixture",symbols=["2330"],
            available_at=self.now,expiry="2027-12-31T23:00:00+08:00")
        classify_event(self.o,self.event,event_type="SUBSTANTIVE",topic="ORDERS")
    def tearDown(self):
        self.o.close();self.a.close();self.tmp.cleanup()
    def test_heat_coverage_dedup(self):
        days=[(date(2026,11,1)+timedelta(days=i)).isoformat() for i in range(33)]
        records=[dict(day=d,source="brief",canonical_id=d,available_at="2026-12-04T00:00:00+08:00") for d in days]
        cov={d:["brief"] for d in days}
        self.assertEqual(heat(days,records+records,cov,["brief"],"brief",asof="2026-12-04T00:00:00+08:00")["ratio"],1)
        cov.pop(days[0])
        self.assertIsNone(heat(days,records,cov,["brief"],"brief",asof="2026-12-04T00:00:00+08:00")["ratio"])
        self.assertIsNone(heat(days,[],{d:["brief"] for d in days},["brief"],"brief",asof="2026-12-04T00:00:00+08:00")["ratio"])
    def test_milestone_causality_and_watch_isolation(self):
        with self.assertRaises(ValueError):
            append_milestone(self.a,self.o,case_id="c",milestone="FIRST_RECOGNITION",
                snapshot="e:1",occurred_at="2027-01-01T00:00:00+08:00",available_at=self.now)
        watch_rule(self.a,dict(id="r",version="1",entry="verified",exit="expired",follow="predeclared",
                               counterexample="no follow",source="fixture"))
        watch_transition(self.a,self.o,key="c:enter",rule_key="r:1",snapshot="e:1",action="ENTER",
                         reason="verified",asof=self.now,sessions=self.days)
        with self.assertRaises(ValueError):
            self.a.enriched("c:enter","e:1",dict(signal_id="new"),self.o,self.now,lambda *_:True)
    def test_mature_unknown_and_failure(self):
        watch_rule(self.a,dict(id="r",version="1",entry="verified",exit="expired",follow="predeclared",counterexample="no follow",source="fixture"))
        watch_transition(self.a,self.o,key="c",rule_key="r:1",snapshot="e:1",action="ENTER",reason="verified",asof=self.now,sessions=self.days)
        e=dict(day=self.days[15],symbol="2330",source="fixture",version="1",available_at=self.now,coverage_complete=False,follow=False)
        with self.assertRaises(ValueError):
            watch_outcome(self.a,"c",15,sessions=self.days,evidence=e,attribution="missing")
        watch_transition(self.a,self.o,key="d",rule_key="r:1",snapshot="e:1",action="ENTER",reason="verified",asof=self.now,sessions=self.days)
        self.now=at(self.days[15],"13:31:00");e["available_at"]=self.now
        watch_outcome(self.a,"c",15,sessions=self.days,evidence=e,attribution="missing")
        self.assertEqual(self.a.get("watch_score","c:15",self.now)["outcome"],"UNKNOWN")
        watch_outcome(self.a,"d",15,sessions=self.days,evidence=dict(e,coverage_complete=True),attribution="no follow")
        self.assertTrue(self.a.get("watch_score","d:15",self.now)["failure"])
    def test_daily_scan_once(self):
        calls=[]
        def run(*a,**k):calls.append(1);return dict(result="fixture")
        daily_scan(self.a,self.o,self.days[0],["e:1"],usage_path="unused",reserve_tokens=10,runner=run)
        with self.assertRaises(ValueError):
            daily_scan(self.a,self.o,self.days[0],["e:1"],usage_path="unused",reserve_tokens=10,runner=run)
        self.assertEqual(len(calls),1)

    def test_only_recognized_surface_signal_can_be_sealed(self):
        import sqlite3
        path=Path(self.tmp.name)/"surface.db"
        db=sqlite3.connect(path)
        db.execute("CREATE TABLE events(event_id TEXT,source TEXT,kind TEXT,symbol TEXT,received_at TEXT)")
        db.execute("INSERT INTO events VALUES (?,?,?,?,?)",("s","B","signal","2330",self.now))
        db.execute("INSERT INTO events VALUES (?,?,?,?,?)",("w","WATCH","signal","2330",self.now))
        db.commit();db.close()
        seal_recognized_baseline(self.a,path,"s",dict(signal_id="s",symbol="2330",action="SKIP"),self.now)
        with self.assertRaises(ValueError):
            seal_recognized_baseline(self.a,path,"w",dict(signal_id="w",symbol="2330",action="BUY"),self.now)
        with self.assertRaises(ValueError):
            seal_recognized_baseline(self.a,path,"s",dict(signal_id="s",symbol="9999",action="BUY"),self.now)

if __name__=="__main__":unittest.main()
