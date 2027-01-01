import json,sqlite3,tempfile,unittest
from pathlib import Path
from engine import at,digest
from dot_live_integration_v1 import outcomes,code_hashes
from industry_context_v1 import IndustryReader,verify_industry
from industry_research_v1 import IndustryJournal
from dot_cycle_reflection_v1 import due_contexts

class LiveIntegrationTests(unittest.TestCase):
    def test_outcome_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"out.json";t=at("2027-01-04","14:00:00")
            body=dict(schema="dot.verified-outcomes.v1",source_ref="fixture",verified_at=t,
                rows=[dict(signal_id="s",symbol="1234",horizon=3,day="2027-01-04",
                           available_at=t,source_ref="fixture",version="v1",sha256="fixture")])
            p.write_text(json.dumps(dict(body,sha256=digest(body))))
            self.assertIn(("s","1234",3),outcomes(p,t))
            p.write_text(json.dumps(dict(body,sha256="bad")))
            with self.assertRaises(ValueError):outcomes(p,t)
    def test_industry_is_point_in_time(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"objective.db";t=at("2027-01-04","08:00:00")
            j=IndustryJournal(p,"OBJECTIVE","FORWARD",lambda:t)
            j.objective(dict(id="x",version="v1",source="fixture",available_at=t,kind="MAP",
                symbols=["1234"],expiry=at("2027-01-05","08:00:00"),primary=[],secondary=[],purity="UNKNOWN"))
            j.close()
            read=IndustryReader(p);s=dict(symbol="1234")
            self.assertEqual(read(s,at("2027-01-04","07:59:00"))["status"],"UNKNOWN")
            h=read(s,t);self.assertEqual(h["status"],"AVAILABLE");verify_industry(h,"1234",t)
            self.assertEqual(read(dict(symbol="9999"),t)["status"],"UNKNOWN")
            self.assertEqual(read(s,at("2027-01-05","09:00:00"))["status"],"UNKNOWN")
    def test_cycle_contexts_are_account_isolated(self):
        from datetime import date,timedelta
        with tempfile.TemporaryDirectory() as d:
            ledger=Path(d)/"ledger.db";queue=Path(d)/"queue.db"
            days=[(date(2027,1,4)+timedelta(days=i)).isoformat() for i in range(5)]
            db=sqlite3.connect(ledger)
            db.executescript("create table dot_marks(day text); create table paper_decisions(account text,id text,at text,symbol text,action text,intent text); create table paper_results(account text,id text,at text,status text,detail text);")
            db.executemany("insert into dot_marks values (?)",[(x,) for x in days])
            for account in ("A2","B2"):
                db.execute("insert into paper_decisions values (?,?,?,?,?,?)",
                    (account,account,at(days[0],"10:00:00"),"1234","SKIP","{}"))
            db.commit();db.close()
            db=sqlite3.connect(queue);db.execute("create table triggers(id text,at text,payload text)")
            db.execute("insert into triggers values (?,?,?)",("x",at(days[-1],"14:00:00"),json.dumps(dict(through=days[-1]))))
            db.commit();db.close()
            contexts=due_contexts(ledger,queue,at(days[-1],"15:00:00"))
            self.assertEqual(len(contexts),2)
            for c in contexts:self.assertEqual(c["decision"]["decisions"][0]["id"],c["account"])
    def test_materialized_cache_is_idempotent(self):
        import gzip,hashlib
        from surface_history_materialize_v1 import convert,canon,sha
        from recognition_history_v1 import load_caches
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);out=root/"cache"
            db=sqlite3.connect(root/"handoff-index.sqlite3")
            db.executescript("create table current(key text,sha text);create table batches(id text);")
            v=dict(symbol="1234",day="2026-12-31",open=10,high=12,low=9,close=11)
            key="render/daily/1234/2026-12-31";h=sha(canon(v))
            db.execute("insert into current values (?,?)",(key,h))
            db.execute("insert into batches values (?)",("one",));db.commit();db.close()
            with gzip.open(root/"one.jsonl.gz","wb") as f:f.write(canon(dict(key=key,sha256=h,value=v))+b"\n")
            self.assertEqual(convert(root,out)["status"],"MATERIALIZED")
            self.assertEqual(convert(root,out)["status"],"UNCHANGED")
            self.assertEqual(len(load_caches(out)[0][2]["bars"]),1)
    def test_code_seal_inputs_present(self):
        self.assertIn("industry_context_v1.py",code_hashes())

if __name__=="__main__":unittest.main()
