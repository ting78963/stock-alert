import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from datetime import date, timedelta
from engine import at, digest
from recognition_history_v1 import build_history, verify_history, HistoryReader, market_time
from recognition_history_gate_v1 import record_context, record_decision, record_mature, sync_mature, key
from decision_dispatch_v1 import Dispatch
from ai_trade_gate_v1 import snapshot, apply_entry
from test_ai_trade_gate_v1 import Market

class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.days=[(date(2026,11,2)+timedelta(days=i)).isoformat() for i in range(40)
                   if (date(2026,11,2)+timedelta(days=i)).weekday()<5]
        self.day=self.days[-1];self.cut=at(self.day,"10:00:00")
        self.rows=[dict(day=d,symbol="1234",kind="B",status="FORMAL",time="09:30",
                        price=p,published=None,source="B_ARCHIVE",sha256="x")
                   for d,p in zip(self.days[-4:],[100,120,110,115])]
        self.rows+= [dict(self.rows[-1],kind="A"),dict(self.rows[-1],kind="VCP",status="SILENT",source="V_SUPPRESSED"),
                     dict(self.rows[-1],kind="VCP",source="V_INDEX")]
        self.cache=(at(self.days[0],"08:00:00"),"cache",dict(events=self.rows,bars=[]))
    def test_windows_dedup_and_rebound(self):
        h=build_history("1234",self.cut,self.days,[self.cache],[])
        self.assertEqual(h["lifetime_observed_days"],4)
        self.assertEqual(h["windows"]["5"]["observed_days"],4)
        self.assertTrue(h["pullback_restrength"])
        self.assertEqual(len(h["events"]),5)
        self.assertEqual(len(h["events"][-2]["records"]),2)
        verify_history(h,"1234",self.cut)
        with self.assertRaises(ValueError):verify_history(dict(h,sha256="wrong"),"1234",self.cut)
    def test_future_cache_and_late_receipt(self):
        future=(at(self.day,"11:00:00"),"future",self.cache[2])
        local=[dict(event_id="x",source="B",kind="signal",symbol="1234",trade_day=self.day,
                    signal_at=at(self.day,"09:10:00"),published_at=at(self.day,"09:11:00"),
                    received_at=at(self.day,"11:00:00"),context_json=json.dumps(dict(signal_class="B")))]
        h=build_history("1234",self.cut,self.days,[future],local)
        self.assertEqual(h["lifetime_observed_days"],0)
        self.assertEqual(h["coverage"],"RELAY_ONLY")
        self.assertIsNone(h["pullback_restrength"])
    def test_unknown_and_source_type(self):
        rows=[dict(self.rows[0],time=None,price=None)]
        h=build_history("1234",self.cut,self.days,[(self.cache[0],"z",dict(events=rows,bars=[]))],[])
        self.assertIsNone(h["price_path"][0]["price"])
        self.assertIsNone(h["pullback_restrength"])
        self.assertIsNone(market_time(self.day,"bad"))
    def test_same_context_for_both_accounts_and_gate(self):
        h=build_history("1234",self.cut,self.days,[self.cache],[])
        signal=dict(id="signal:1",day=self.day,symbol="1234",received_at=self.cut)
        m=Market()
        try:
            a=snapshot(m,"A2",signal,[],None,self.cut,"FORWARD",h)
            b=snapshot(m,"B2",signal,[],None,self.cut,"FORWARD",h)
            self.assertEqual(a["snapshot"]["recognition_history"],b["snapshot"]["recognition_history"])
            proposal=dict(context_sha256=digest(a),completed_at=self.cut,run_id="fixture",
                result=dict(decision="SKIP",reason="fixture",evidence=[],uncertainties=[]))
            self.assertFalse(apply_entry(m,a,proposal,signal,[],None,self.cut))
            with self.assertRaises(ValueError):
                snapshot(m,"A2",signal,[],None,self.cut,"FORWARD",dict(h,symbol="9999"))
        finally:m.db.close()
    def test_mature_identity_availability_and_replay(self):
        cut=at(self.days[0],"10:00:00")
        h=build_history("1234",cut,self.days,[],[])
        signal=dict(id="signal:fixture",symbol="1234",received_at=cut)
        day=self.days[3]
        now=at(day,"13:30:00")
        evidence=dict(signal_id=signal["id"],symbol="1234",horizon=3,day=day,
                      source_ref="fixture",version="fixture-v1",sha256=digest(["fixture"]),available_at=now)
        with tempfile.TemporaryDirectory() as d:
            dispatch=Dispatch(Path(d)/"dispatch.db",lambda:now)
            try:
                ident=record_context(dispatch,"A2",signal,h)
                calls=[]
                def provider(sid,sym,n,target,when):
                    calls.append((sid,sym,n,target,when))
                    return evidence
                sync_mature(dispatch,self.days,at(day,"13:29:59"),provider)
                self.assertEqual(calls,[])
                sync_mature(dispatch,self.days,now,lambda *args:None)
                self.assertIsNone(dispatch.get(ident,"HISTORY_D3"))
                for bad in (dict(evidence,horizon=7),dict(evidence,version=None),
                            dict(evidence,available_at=at(day,"13:30:01"))):
                    with self.assertRaises(ValueError):
                        record_mature(dispatch,"A2",signal["id"],3,self.days,bad,now)
                    with self.assertRaises(ValueError):
                        sync_mature(dispatch,self.days,now,lambda *args:bad)
                    self.assertIsNone(dispatch.get(ident,"HISTORY_D3"))
                sync_mature(dispatch,self.days,now,provider)
                sync_mature(dispatch,self.days,now,provider)
                self.assertEqual(calls,[(signal["id"],"1234",3,day,now)])
                self.assertEqual(dispatch.get(ident,"HISTORY_D3"),evidence)
                record_mature(dispatch,"A2",signal["id"],3,self.days,evidence,now)
                with self.assertRaises(ValueError):
                    record_mature(dispatch,"A2",signal["id"],3,self.days,dict(evidence,version="fixture-v2"),now)
                self.assertEqual(dispatch.get(ident,"HISTORY_D3"),evidence)
                self.assertIsNone(dispatch.get(ident,"HISTORY_D7"))
                self.assertIsNone(dispatch.get(ident,"HISTORY_D15"))
            finally:dispatch.close()
    def test_reader_and_maturity_append_only(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);db=sqlite3.connect(p/"surface.db")
            db.execute("CREATE TABLE events(event_id TEXT,source TEXT,kind TEXT,trade_day TEXT,symbol TEXT,signal_at TEXT,published_at TEXT,received_at TEXT,context_json TEXT,digest TEXT)")
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?)",("1","B","signal",self.day,"1234",
                at(self.day,"09:30:00"),at(self.day,"09:31:00"),at(self.day,"09:32:00"),
                json.dumps(dict(signal_class="B",recognition_price=115)),"fixture"))
            db.commit();db.close()
            h=HistoryReader(p/"surface.db",p/"empty",self.days)(dict(symbol="1234"),self.cut)
            self.assertEqual(h["lifetime_observed_days"],1)
            dispatch=Dispatch(p/"dispatch.db",lambda:self.cut)
            try:
                s=dict(id="signal:1",symbol="1234",received_at=self.cut)
                ident=record_context(dispatch,"A2",s,h)
                record_context(dispatch,"A2",s,h)
                record_decision(dispatch,ident,"SKIP","fixture")
                with self.assertRaises(ValueError):
                    record_mature(dispatch,"A2","signal:1",3,self.days,
                                  dict(day=self.day,source_ref="fixture",sha256="x",available_at=self.cut),self.cut)
            finally:dispatch.close()
if __name__=="__main__":unittest.main()
