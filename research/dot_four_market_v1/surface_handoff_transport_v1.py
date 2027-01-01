"""Private #125 handoff adapter. No credentials in arguments or output."""
import argparse
import hashlib
import gzip
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
import tempfile
import uuid
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request

LIMIT = 40_000_000
BLOCK = 1024 * 1024

def digest(path):
    h=hashlib.sha256()
    with Path(path).open("rb") as f:
        for b in iter(lambda:f.read(BLOCK),b""):h.update(b)
    return h.hexdigest()

def write_json(path, obj):
    with Path(path).open("x",encoding="utf8") as f:
        json.dump(obj,f,sort_keys=True,separators=(",",":"))

def verify_parts(directory):
    directory=Path(directory)
    m=json.loads((directory/"manifest.json").read_text(encoding="utf8"))
    h=hashlib.sha256();total=0
    for i,p in enumerate(m["parts"]):
        if p["name"]!=f"part-{i:03d}" or not 0<p["bytes"]<LIMIT:
            raise ValueError("part_descriptor")
        f=directory/p["name"]
        if f.stat().st_size!=p["bytes"] or digest(f)!=p["sha256"]:
            raise ValueError("part_hash")
        with f.open("rb") as src:
            for b in iter(lambda:src.read(BLOCK),b""):h.update(b);total+=len(b)
    if h.hexdigest()!=m["sha256"] or total!=m["bytes"]:
        raise ValueError("combined_hash")
    return m

def prepare(root, batch):
    root=Path(root).resolve()
    if str(uuid.UUID(batch))!=batch:raise ValueError("batch")
    manifest=json.loads((root/(batch+".manifest.json")).read_text(encoding="utf-8-sig"))
    rb=root/(batch+".readback.json")
    readback=json.loads(rb.read_text(encoding="utf-8-sig")) if rb.exists() else manifest
    archive=root/(batch+".jsonl.gz")
    if not (manifest["batch"]==readback["batch"]==batch and
            manifest["count"]==readback["count"] and
            manifest["sha256"]==readback["sha256"]==digest(archive)):
        raise ValueError("source_integrity")
    if not rb.exists():
        count=0
        with gzip.open(archive,"rb") as f:
            for line in f:
                row=json.loads(line)
                value=json.dumps(row["value"],sort_keys=True,separators=(",",":"),
                                 ensure_ascii=True,default=str).encode()
                if hashlib.sha256(value).hexdigest()!=row["sha256"]:raise ValueError("row_hash")
                count+=1
        if count!=manifest["count"]:raise ValueError("row_count")
    parent=root/"private-parts";parent.mkdir(exist_ok=True)
    dest=parent/batch
    if dest.exists():
        m=verify_parts(dest)
        if m["sha256"]!=manifest["sha256"]:raise ValueError("existing_conflict")
        return m
    size=archive.stat().st_size
    step=min(LIMIT-1,(size+1)//2) if size>=2 else 1
    temp=Path(tempfile.mkdtemp(prefix="prepare-",dir=parent))
    parts=[]
    with archive.open("rb") as src:
        while True:
            chunk=src.read(step)
            if not chunk:break
            name=f"part-{len(parts):03d}"
            with (temp/name).open("xb") as out:out.write(chunk)
            parts.append(dict(name=name,bytes=len(chunk),sha256=hashlib.sha256(chunk).hexdigest()))
    m=dict(schema="surface-hw-parts.v1",batch=batch,count=manifest["count"],
           sha256=manifest["sha256"],bytes=size,captured_at=manifest["captured_at"],parts=parts)
    write_json(temp/"manifest.json",m)
    verify_parts(temp)
    temp.rename(dest)
    return m

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

class Storage:
    """Authenticated Storage API; no upsert, redirects, delete or public URLs."""
    def __init__(self,url,key,token):
        if url.rstrip("/")!="https://leuxqaalhdxoyrgpoind.supabase.co":
            raise ValueError("project_mismatch")
        self.base=url.rstrip("/")+"/storage/v1/object/"
        self.key=key;self.token=token
        self.http=urllib.request.build_opener(NoRedirect())

    def request(self,key,body=None,anonymous=False):
        if not key.startswith(("source/","ack/","results/")) or ".." in key:
            raise ValueError("object_scope")
        bucket="hw-surface-handoff-v1/"
        url=self.base+("authenticated/" if body is None else "")+bucket+urllib.parse.quote(key,safe="/")
        headers={"apikey":self.key}
        if not anonymous:headers["Authorization"]="Bearer "+self.token
        if body is not None:
            headers.update({"Content-Type":"application/octet-stream","x-upsert":"false"})
        req=urllib.request.Request(url,data=body,headers=headers,method="GET" if body is None else "POST")
        try:
            with self.http.open(req,timeout=90) as r:return r.read()
        except urllib.error.HTTPError as e:
            code=e.code
            if code==400:
                try:
                    detail=json.loads(e.read(8192))
                    nested=int(detail.get("statusCode",0))
                    if nested in (401,403):code=nested
                except (ValueError,TypeError):pass
            e.close()
            raise StorageError(code) from None

class StorageError(Exception):
    def __init__(self,code):self.code=code;super().__init__("storage_http_"+str(code))

def open_state(root):
    db=sqlite3.connect(Path(root)/"private-transfer-state.sqlite3")
    db.executescript("""
      create table if not exists objects(key text primary key,sha text not null,state text not null);
      create table if not exists meta(key text primary key,value text not null);
      create table if not exists batches(id text primary key,sha text not null,state text not null);
    """)
    return db

def put_once(db,storage,key,data):
    h=hashlib.sha256(data).hexdigest()
    old=db.execute("select sha,state from objects where key=?",(key,)).fetchone()
    if old:
        if old[0]!=h:raise ValueError("object_conflict")
        if old[1]=="UPLOADED":return False
        raise RuntimeError("upload_uncertain_review_required")
    with db:db.execute("insert into objects values (?,?,?)",(key,h,"UPLOADING"))
    storage.request(key,data)
    with db:db.execute("update objects set state='UPLOADED' where key=?",(key,))
    return True

def policy(root,profile):
    """Private, administrator-verified policy receipt is required before any upload."""
    p=Path(root)/"handoff-policy-ready.json"
    if not p.exists():raise RuntimeError("policy_not_verified")
    d=json.loads(p.read_text(encoding="utf8"))
    if (d.get("schema")!="surface-hw-policy.v1" or d.get("policy_ready") is not True
        or not re.fullmatch(r"[0-9a-f]{64}",str(d.get("policy_sha256",""))) or not d.get("verified_at")
        or str(uuid.UUID(d["surface_uid"]))!=d["surface_uid"]
        or str(uuid.UUID(d["hw_uid"]))!=d["hw_uid"] or d["surface_uid"]==d["hw_uid"]
        or d["surface_uid"]!=profile["UID"]):
        raise RuntimeError("policy_identity_mismatch")
    return d

def probe(db,storage,pol):
    row=db.execute("select value from meta where key='probe_nonce'").fetchone()
    if row:nonce=row[0]
    else:
        nonce=str(uuid.uuid4())
        with db:db.execute("insert into meta values ('probe_nonce',?)",(nonce,))
    payload=json.dumps({"schema":"surface-hw-probe.v1","nonce":nonce},sort_keys=True).encode()
    put_once(db,storage,"source/probe/"+nonce+".json",payload)
    # Only a verified HW policy may create this ACK. Absence never permits data upload.
    try:ack=json.loads(storage.request("ack/probe-"+nonce+".json"))
    except StorageError as e:
        if e.code in (400,403,404):return False
        raise
    if (ack.get("schema")!="surface-hw-probe-ack.v1" or ack.get("nonce")!=nonce
        or ack.get("sha256")!=hashlib.sha256(payload).hexdigest()
        or ack.get("hw_subject")!=pol["hw_uid"]):
        raise RuntimeError("hw_probe_mismatch")
    checked=db.execute("select value from meta where key='negative_probe_policy'").fetchone()
    if not checked or checked[0]!=pol["policy_sha256"]:
        source="source/probe/"+nonce+".json"
        probes=[(source,None,True,(401,403,404)),
                (source,None,False,(401,403,404)),
                ("source/probe/denied-"+nonce+".json",b"non-sensitive",True,(401,403)),
                ("ack/denied-"+nonce+".json",b"non-sensitive",False,(401,403))]
        for key,body,anonymous,allowed in probes:
            try:storage.request(key,body,anonymous=anonymous)
            except StorageError as e:
                if e.code in allowed:continue
                raise
            raise RuntimeError("unexpected_permission_grant")
        with db:db.execute("insert or replace into meta values ('negative_probe_policy',?)",
                           (pol["policy_sha256"],))
    return True

def sync_ready(root,profile,storage):
    pol=policy(root,profile)
    db=open_state(root)
    try:
        if not probe(db,storage,pol):return {"status":"WAITING_HW_PROBE"}
        # The existing stage index contains only newly added or changed key/hash rows.
        index=sqlite3.connect((Path(root)/"handoff-index.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)
        try:batches=[r[0] for r in index.execute("select id from batches order by rowid")]
        finally:index.close()
        uploaded=0;acked=0
        for batch in batches:
            prior=db.execute("select state from batches where id=?",(batch,)).fetchone()
            if prior and prior[0]=="ACKED":
                acked+=1;continue
            m=prepare(root,batch)
            directory=Path(root)/"private-parts"/batch
            with db:db.execute("insert or ignore into batches values (?,?,'PENDING')",(batch,m["sha256"]))
            changed=False
            # Immutable objects first; the manifest marks the batch ready for HW.
            for part in m["parts"]:
                changed |= put_once(db,storage,"source/"+batch+"/"+part["name"],(directory/part["name"]).read_bytes())
            changed |= put_once(db,storage,"source/"+batch+"/manifest.json",
                                (directory/"manifest.json").read_bytes())
            if changed:uploaded+=1
            try:ack=json.loads(storage.request("ack/"+batch+".json"))
            except StorageError as e:
                if e.code in (400,403,404):continue
                raise
            if (ack.get("schema")!="surface-hw-ack.v1" or ack.get("batch")!=batch
                or ack.get("sha256")!=m["sha256"] or ack.get("count")!=m["count"]
                or ack.get("hw_subject")!=pol["hw_uid"] or ack.get("import_status")!="VERIFIED"):
                raise RuntimeError("batch_ack_mismatch")
            with db:db.execute("update batches set state='ACKED' where id=? and sha=?",(batch,m["sha256"]))
            acked+=1
        return dict(status="SYNC_CHECKED",batches=len(batches),uploaded_batches=uploaded,acked_batches=acked)
    finally:db.close()

def run_sync(root,profile_path):
    if not (Path(root)/"handoff-policy-ready.json").is_file():
        return {"status":"BLOCKED_POLICY_NOT_VERIFIED"}
    here=Path(__file__).resolve().parent
    workspace=here.parents[0]
    code=here if (here/"surface_dashboard_sync_v1.py").is_file() else (
        workspace/"research"/"dot_market_20261228"/"recognition_history_candidate"/"research"/"dot_four_market_v1")
    sys.path.insert(0,str(code))
    from surface_dashboard_sync_v1 import session_from_profile
    cfg,auth=session_from_profile(profile_path)
    policy(root,cfg)
    storage=Storage(cfg["URL"],cfg["PUBLISHABLE_KEY"],auth())
    return sync_ready(root,cfg,storage)

def daily(root,profile_path,stage_config):
    """Post-maintenance hook. Configuration is local and never sourced from issues."""
    if not (Path(root)/"handoff-policy-ready.json").is_file():
        return {"status":"BLOCKED_POLICY_NOT_VERIFIED"}
    # Complete the two-endpoint handshake before accessing any source data.
    status=run_sync(root,profile_path)
    if status["status"]!="SYNC_CHECKED":return status
    cfg=json.loads(Path(stage_config).read_text(encoding="utf8"))
    required={"target","identity","known_hosts","surface_db","archive_root"}
    if set(cfg)!=required or not all(isinstance(v,str) and v for v in cfg.values()):
        raise ValueError("stage_config")
    here=Path(__file__).resolve().parent
    code=here if (here/"surface_hw_handoff_v1.py").is_file() else (
        here.parent/"research"/"dot_market_20261228"/"recognition_history_candidate"/"research"/"dot_four_market_v1")
    sys.path.insert(0,str(code))
    from surface_hw_handoff_v1 import stage
    staged=stage(SimpleNamespace(**cfg,output=str(root)))
    sent=run_sync(root,profile_path)
    return {"status":sent["status"],"staged_count":staged["count"],
            "uploaded_batches":sent.get("uploaded_batches",0),"acked_batches":sent.get("acked_batches",0)}

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--root",required=True);p.add_argument("--batch")
    p.add_argument("--sync",action="store_true");p.add_argument("--profile")
    p.add_argument("--stage-config",help="Private post-maintenance source configuration")
    a=p.parse_args()
    if a.sync:
        if not a.profile:p.error("--profile required")
        try:print(json.dumps(daily(a.root,a.profile,a.stage_config) if a.stage_config else run_sync(a.root,a.profile)))
        except Exception as e:
            print(json.dumps({"status":"BLOCKED","reason":type(e).__name__}))
            sys.exit(1)
    else:
        if not a.batch:p.error("--batch required")
        m=prepare(a.root,a.batch)
        print(json.dumps(dict(status="PARTS_VERIFIED",batch=m["batch"],count=m["count"],
              sha256=m["sha256"],parts=[{k:v for k,v in x.items()} for x in m["parts"]])))
