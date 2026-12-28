import hashlib,json,sqlite3,tempfile,unittest
from pathlib import Path
from engine import at,digest
from governance_v1 import Budget,Governance,session_window
from evidence_archive_v1 import Archive
from contract_v1 import Store,envelope
from seal import verify

ROOT=Path(__file__).parent
DAYS=json.loads((ROOT/"twse_calendar_2027.json").read_text(encoding="utf-8-sig"))["days"][:20]

class ResearchGates(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name)
        self.now="2026-12-29T00:00:00.000000+00:00"
        self.clock=lambda:self.now
        self.b=Budget(self.p/"budget.sqlite3")
        self.g=Governance(self.p/"a.sqlite3","FORWARD","A1",self.b,self.clock)
    def tearDown(self):
        self.g.close();self.b.close();self.tmp.cleanup()
    def hyp(self,account="A1"):
        seal=ROOT/"FORWARD_SEAL_20261228.json"
        return dict(id="h1",account=account,strategy="candidate",version="v1",source="DOTA",
          purpose="test",control="baseline",method="predefined",min_samples=2,sessions=DAYS,
          metric="net",direction="HIGH",success=2,failure=0,counterevidence="negative risk",
          cost="net",risk="drawdown",efficiency="exposure",insufficient="extend",scope="PUBLIC",
          research_key="key1",novelty_ref="prior-index",seal_path=str(seal),
          seal_sha256=verify(seal,DAYS[0]))
    def doc(self,name,body):
        p=self.p/name;raw=json.dumps(body).encode();p.write_bytes(raw)
        return dict(path=str(p),sha256=hashlib.sha256(raw).hexdigest())
    def test_calendar_and_scope(self):
        self.assertTrue(session_window(DAYS));self.assertFalse(session_window(DAYS[1:]+[DAYS[0]]))
        h=self.hyp();h["scope"]="BRIEF"
        with self.assertRaises(ValueError):self.g.hypothesis(h)
        self.g.hypothesis(self.hyp())
        with self.assertRaises(ValueError):self.g.hypothesis(self.hyp())
        with self.assertRaises(ValueError):self.g.list("B1","hypothesis")
    def test_forward_requires_proof_and_hamilton_for_b(self):
        self.g.hypothesis(self.hyp())
        self.now=at(DAYS[-1],"14:00:00")
        samples=[dict(id="s"+str(i),day=DAYS[i],available_at=at(DAYS[i],"13:30:00")) for i in range(2)]
        ids=[x["id"] for x in samples]
        proof=self.doc("proof.json",dict(version="v1",sample_ids=ids,metric_value=3,
            counterexample=False,source_ref="test",available_at=self.now))
        att=self.doc("att.json",dict(hypothesis="h1",sample_ids=ids,source_ref="test",
            recorded_at="2026-12-29T00:00:00+00:00"))
        with self.assertRaises(ValueError):
            self.g.validate("A1","h1",samples=samples,metric_value=3,counterexample=False,
                evidence_ref=proof,unseen_ref=None)
        v=self.g.validate("A1","h1",samples=samples,metric_value=3,counterexample=False,
            evidence_ref=proof,unseen_ref=att)
        self.assertEqual((v["grade"],v["outcome"]),("E3","PASS"))
        self.g.promote("A1","h1","v2")
        self.assertFalse(self.b.unseen(ids))
    def test_budget_discussion_and_cooldown(self):
        grant=dict(id="test-grant",authorized_by="Hamilton")
        day="2026-12-29"
        for i in range(2):
            self.g.reserve("A1",grant=grant,topic="t"+str(i),scene=str(i),day=day,tokens=100)
        with self.assertRaises(ValueError):
            self.g.reserve("A1",grant=grant,topic="t3",scene="3",day=day,tokens=100)
        with self.assertRaises(ValueError):self.g.message("A1","0",number=7,text="x",evidence="",conclusion="")
        self.g.message("A1","0",number=1,text="test",evidence="e",conclusion="c")
        self.g.close_discussion("A1","0",outputs=[],evidence="e",conclusion="c")
        self.now="2026-12-30T00:00:00.000000+00:00"
        with self.assertRaises(ValueError):
            self.g.reserve("A1",grant=grant,topic="t0",scene="next",day="2026-12-30",tokens=1,evidence_ref="e")
        self.g.reserve("A1",grant=grant,topic="t0",scene="next",day="2026-12-30",tokens=1,evidence_ref="new")
    def test_brief_and_future_case_isolation(self):
        case=dict(id="c",source_account="A2",timeline="FORWARD",cycle="c1",environment="e",
          decision="d",result="r",counterfactual="cf",success="s",failure="f",refutation="r",
          version="v",grade="E3",available_at=at(DAYS[-1],"14:00:00"),cycle_end=DAYS[-1],
          sessions=DAYS,session_count=20,scope="BRIEF")
        case["sha256"]=digest(case)
        with self.assertRaises(ValueError):self.g.receive_case("A1",case)
        h=Governance(self.p/"h.sqlite3","HISTORICAL","A2",self.b,self.clock)
        try:
            with self.assertRaises(ValueError):h.receive_case("A2",case)
        finally:h.close()
    def test_append_only(self):
        self.g.hypothesis(self.hyp())
        with self.assertRaises(sqlite3.IntegrityError):
            self.g.db.execute("DELETE FROM records")

class ArchiveContract(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name)
        self.now="2026-12-29T00:45:00.000000+00:00";self.clock=lambda:self.now
    def tearDown(self):self.tmp.cleanup()
    def test_archive_provenance_and_asof(self):
        a=Archive(self.p/"archive.sqlite3",self.clock)
        try:
            kw=dict(day="2026-12-29",flex={"type":"flex","contents":{"test":1}},
              generated_at="2026-12-29T00:30:00+00:00",published_at="2026-12-29T00:35:00+00:00",
              source_ref="delivery:test",version="v1",target=50)
            e=a.brief(**kw);self.assertEqual(e,a.brief(**kw))
            self.assertFalse(a.export("2026-12-29T00:40:00+00:00")["briefs"])
            self.assertEqual(a.export()["briefs"][kw["day"]]["sha256"],e["sha256"])
            with self.assertRaises(ValueError):a.brief(**dict(kw,target=60))
        finally:a.close()
    def test_contract_ack_replay_permissions(self):
        def make(**over):
            kw=dict(timeline="FORWARD",account="A1",kind="summary",source_id="s",revision="1",
              occurred_at=self.now,available_at=self.now,scope="PUBLIC",payload={"cash":1},clock=self.clock)
            return envelope(**dict(kw,**over))
        e=make();p=Store(self.p/"out.sqlite3","PUBLISHER",self.clock)
        r=Store(self.p/"in.sqlite3","RECEIVER",self.clock)
        reader=Store(self.p/"in.sqlite3","READER",self.clock)
        try:
            p.append(e);receipt=r.append(e);self.assertEqual(r.append(e),receipt)
            p.ack(receipt);self.assertEqual(p.pending(),[])
            self.assertEqual(len(reader.read()),1)
            with self.assertRaises(ValueError):reader.append(e)
            with self.assertRaises(ValueError):r.append(make(payload={"cash":2}))
            with self.assertRaises(ValueError):make(scope="BRIEF")
            with self.assertRaises(ValueError):make(payload={"api_key":"redacted"})
            with self.assertRaises(ValueError):make(available_at="2027-01-01T00:00:00+00:00")
        finally:p.close();r.close();reader.close()
if __name__=="__main__":unittest.main()
