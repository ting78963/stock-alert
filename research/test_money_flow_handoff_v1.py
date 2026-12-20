import io
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from datetime import datetime,timezone,timedelta
from unittest.mock import patch

from money_flow_handoff_v1 import Outbox,pack,receive,make_ingest_app,Conflict
from money_flow_signal_archive_v1 import Archive,TPE
from money_flow_delivery_receipt_v1 import make_receipt

def card(i):
    return {"type":"flex","altText":str(i),"contents":{"type":"bubble"}}

class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        self.outpath=root/"out.db";self.inpath=root/"in.db"
        self.out=Outbox(self.outpath);self.addCleanup(self.out.close)
        self.a=Archive(self.inpath);self.addCleanup(self.a.close)
        self.t=datetime.now(timezone.utc)-timedelta(minutes=2)
        self.day=self.t.astimezone(TPE).date().isoformat()
        self.rec=self.t.astimezone(TPE).strftime("%H:%M:%S")
        self.b={"schema":"b_signal_event_v1","signal_class":"A","date":self.day,
                "stock_id":"2330","recognition_time":self.rec,"live_known_time":self.rec,
                "line_sent":True,"flex_v3_sent":True,"flex_v3_sent_at_utc":self.t.isoformat(),
                "line_retry_key":str(uuid.uuid5(uuid.NAMESPACE_URL,f"b-signal:{self.day}|2330|A|{self.rec}")),
                "line_flex_v3_snapshot":card("B"),"line_indicator_snapshot_v1":{"test":1},
                "future_outcome":900,"LINE_TOKEN":"never-copy","to":"never-copy"}
        self.v=make_receipt(source="VCP",kind="signal",day=self.day,retry=str(uuid.uuid4()),
           messages=[card("VCP")],event={"date":self.day,"stock_id":"2330","recognition_time":self.rec},
           published_at=self.t)
    def test_whitelist_and_file_stage(self):
        source=Path(self.tmp.name)/"source.json";source.write_text(json.dumps(self.b))
        before=source.read_bytes()
        self.assertTrue(self.out.stage_file("B",source))
        self.assertFalse(self.out.stage_file("B",source))
        self.assertEqual(source.read_bytes(),before)
        env=pack("B",self.b)
        self.assertNotIn("LINE_TOKEN",env["payload"])
        self.assertNotIn("to",env["payload"])
        self.assertNotIn("future_outcome",env["payload"])
        self.assertEqual(env["payload"]["line_flex_v3_snapshot"],card("B"))
    def test_lost_ack_restart_and_dedup(self):
        self.out.stage("B",self.b);self.out.stage("DELIVERY",self.v)
        def lost(env):
            receive(self.a,env)
            raise TimeoutError()
        with self.assertRaises(TimeoutError):self.out.deliver_once(lost)
        restart=Outbox(self.outpath);self.addCleanup(restart.close)
        self.assertEqual(restart.deliver_once(lambda e:receive(self.a,e)),"ACK")
        self.assertEqual(restart.deliver_once(lambda e:receive(self.a,e)),"ACK")
        self.assertEqual(restart.deliver_once(lambda e:receive(self.a,e)),"EMPTY")
        self.assertEqual(len(self.a.tracking_intents()),1)
        self.assertEqual(len(self.a.events_as_of(self.day,datetime.now(timezone.utc))),2)
        self.assertEqual(self.a.events_as_of(self.day,self.t),[])
    def test_tamper_and_conflict(self):
        env=pack("B",self.b)
        self.assertEqual(receive(self.a,env)["status"],"ACK")
        changed={**self.b,"line_flex_v3_snapshot":card("changed")}
        with self.assertRaises(Conflict):receive(self.a,pack("B",changed))
        env["payload"]["stock_id"]="6166"
        with self.assertRaises(ValueError):receive(self.a,env)
    def test_invalid_ack_not_done(self):
        self.out.stage("B",self.b)
        with self.assertRaises(ValueError):self.out.deliver_once(lambda e:{"status":"ACK"})
        self.assertEqual(self.out.deliver_once(lambda e:receive(self.a,e)),"ACK")
    def test_partial_eod_resume(self):
        e=make_receipt(source="F15",kind="eod",day=self.day,retry=str(uuid.uuid4()),
                      messages=[card(1),card(2)],total=2,published_at=self.t)
        envelope=pack("DELIVERY",e)
        original=self.a.capture
        calls=0
        def interrupted(**kw):
            nonlocal calls
            calls+=1
            if calls==2:raise OSError("synthetic crash")
            return original(**kw)
        with patch.object(self.a,"capture",side_effect=interrupted):
            with self.assertRaises(OSError):receive(self.a,envelope)
        self.assertEqual(self.a.db.execute("SELECT COUNT(*) FROM events").fetchone()[0],1)
        self.assertIsNone(self.a.db.execute("SELECT acked_at FROM handoff_inbox").fetchone()[0])
        self.assertEqual(receive(self.a,envelope)["status"],"ACK")
        self.assertEqual(self.a.db.execute("SELECT COUNT(*) FROM events").fetchone()[0],2)
        self.assertEqual(self.a.tracking_intents(),[])
    def test_private_receiver(self):
        app=make_ingest_app(self.inpath,bearer="x"*32)
        status=[];raw=json.dumps(pack("B",self.b)).encode()
        def call(**kw):
            env={"REQUEST_METHOD":"POST","PATH_INFO":"/receipts","CONTENT_TYPE":"application/json",
                 "CONTENT_LENGTH":str(len(raw)),"wsgi.input":io.BytesIO(raw)}
            return app({**env,**kw},lambda s,h:status.append(s))
        call();self.assertEqual(status[-1],"401 Unauthorized")
        auth={"HTTP_AUTHORIZATION":"Bearer "+"x"*32}
        call(**auth,REQUEST_METHOD="GET");self.assertEqual(status[-1],"405 Method Not Allowed")
        call(**auth,CONTENT_LENGTH="999999");self.assertEqual(status[-1],"413 Payload Too Large")
        body=call(**auth);self.assertEqual(status[-1],"200 OK")
        self.assertEqual(json.loads(body[0])["status"],"ACK")
        self.assertEqual(self.a.db.execute("SELECT COUNT(*) FROM events").fetchone()[0],1)

if __name__=="__main__":unittest.main()
