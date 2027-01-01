import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
import surface_handoff_transport_v1 as h

def fixture(root):
    batch=str(uuid.uuid4())
    rows=[]
    for n in range(3):
        value={"n":n}
        raw=json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()
        rows.append(dict(key="fixture/"+str(n),value=value,sha256=hashlib.sha256(raw).hexdigest()))
    data=gzip.compress(b"".join(json.dumps(r).encode()+b"\n" for r in rows))
    (root/(batch+".jsonl.gz")).write_bytes(data)
    m=dict(batch=batch,count=3,sha256=hashlib.sha256(data).hexdigest(),captured_at="fixture")
    (root/(batch+".manifest.json")).write_text(json.dumps(m))
    db=sqlite3.connect(root/"handoff-index.sqlite3")
    db.execute("create table batches(id text primary key)")
    db.execute("insert into batches values (?)",(batch,));db.commit();db.close()
    return batch,m

class Fake:
    def __init__(self):self.objects={};self.hw="";self.writes=0
    def request(self,key,body=None,anonymous=False):
        if anonymous or (body is not None and key.startswith("ack/")) or (body is None and key.startswith("source/")):
            raise h.StorageError(403)
        if body is not None:
            if key in self.objects:raise h.StorageError(409)
            self.objects[key]=body;self.writes+=1;return b"{}"
        if key not in self.objects:raise h.StorageError(404)
        return self.objects[key]

class HandoffTests(unittest.TestCase):
    def test_probe_upload_ack_and_no_repeat(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);batch,m=fixture(p)
            surface,hw=str(uuid.uuid4()),str(uuid.uuid4())
            pol=dict(schema="surface-hw-policy.v1",policy_ready=True,surface_uid=surface,
                     hw_uid=hw,policy_sha256="a"*64,verified_at="fixture")
            (p/"handoff-policy-ready.json").write_text(json.dumps(pol))
            storage=Fake()
            self.assertEqual(h.sync_ready(p,{"UID":surface},storage)["status"],"WAITING_HW_PROBE")
            key=next(iter(storage.objects));nonce=key.split("/")[-1][:-5]
            storage.objects["ack/probe-"+nonce+".json"]=json.dumps(dict(
                schema="surface-hw-probe-ack.v1",nonce=nonce,
                sha256=hashlib.sha256(storage.objects[key]).hexdigest(),hw_subject=hw)).encode()
            result=h.sync_ready(p,{"UID":surface},storage)
            self.assertEqual(result["uploaded_batches"],1)
            storage.objects["ack/"+batch+".json"]=json.dumps(dict(schema="surface-hw-ack.v1",
                batch=batch,sha256=m["sha256"],count=3,hw_subject=hw,import_status="VERIFIED")).encode()
            self.assertEqual(h.sync_ready(p,{"UID":surface},storage)["acked_batches"],1)
            before=storage.writes
            self.assertEqual(h.sync_ready(p,{"UID":surface},storage)["uploaded_batches"],0)
            self.assertEqual(storage.writes,before)

    def test_no_policy_no_upload(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(h.run_sync(d,None)["status"],"BLOCKED_POLICY_NOT_VERIFIED")

if __name__=="__main__":unittest.main()
