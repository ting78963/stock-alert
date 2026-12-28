import json,sqlite3,tempfile,unittest
from pathlib import Path
from project_v1 import project,deliver,Store,SupabaseTransport
from capture_adapter_v1 import capture_delivery
from evidence_archive_v1 import Archive
from engine import canon

class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name)
        self.now="2026-12-29T00:00:00.000000+00:00";self.clock=lambda:self.now
    def tearDown(self):self.tmp.cleanup()
    def test_readonly_projection_and_ack(self):
        p=self.p/"ledger.sqlite3";db=sqlite3.connect(p)
        db.executescript("""
        CREATE TABLE dot_config(id TEXT,payload TEXT);
        CREATE TABLE paper_decisions(account,id,at,symbol,action,shares,intent,evidence);
        CREATE TABLE paper_results(account,id,at,status,detail);
        CREATE TABLE dot_marks(account,day,payload);
        CREATE TABLE dot_versions(account,version,at,payload);
        CREATE TABLE dot_discussion(seq,account,at,author,payload);
        """)
        db.execute("INSERT INTO dot_config VALUES (?,?)",("timeline",canon({"type":"FORWARD","seal":"s"})))
        db.execute("INSERT INTO dot_config VALUES (?,?)",("created_at",self.now))
        db.execute("INSERT INTO dot_marks VALUES (?,?,?)",("A2","2026-12-28",canon({"cash_cents":100,"positions":[]})))
        db.commit();db.close()
        out=self.p/"out.sqlite3"
        self.assertEqual(project(p,out,"FORWARD",self.clock),1)
        self.assertEqual(project(p,out,"FORWARD",self.clock),0)
        receiver=Store(self.p/"receiver.sqlite3","RECEIVER",self.clock)
        class Local:
            def put_readback(self,e):
                receipt=receiver.append(e)
                assert receiver.read(brief=True)[0]["sha256"]==e["sha256"]
                return receipt
        try:
            self.assertEqual(deliver(out,Local(),self.clock),1)
            self.assertEqual(deliver(out,Local(),self.clock),0)
            self.assertEqual(receiver.read(),[])
        finally:receiver.close()
    def test_transport_rejects_nonproject_endpoint(self):
        for url in ("http://example.com","https://x.supabase.co.evil.test","https://x.supabase.co@evil.test"):
            with self.assertRaises(ValueError):SupabaseTransport(url,"public","user")
        SupabaseTransport("https://abc.supabase.co","public","user")
    def test_capture_only_after_success_and_never_resend(self):
        a=Archive(self.p/"a.sqlite3",self.clock);sent=[];errors=[]
        kw=dict(build=lambda:{"type":"flex"},send=lambda c:sent.append(c),archive=a,
            day="2026-12-29",source_ref="test",version="v1",target_of=lambda c:50,
            clock=self.clock,on_error=errors.append)
        try:
            capture_delivery(**kw)
            self.assertEqual(len(sent),1);self.assertEqual(len(a.export()["briefs"]),1)
            capture_delivery(**dict(kw,send=lambda c:False,version="v2"))
            self.assertEqual(len(a.export()["briefs"]),1)
            capture_delivery(**dict(kw,target_of=lambda c:None))
            self.assertEqual(len(sent),2);self.assertEqual(errors,["ValueError"])
        finally:a.close()
if __name__=="__main__":unittest.main()
