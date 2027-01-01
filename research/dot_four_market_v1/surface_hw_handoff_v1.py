"""Private, append-only #125 handoff staging. Uses existing pinned Render SSH read channel.
No credentials or payloads are printed. Delivery to HW requires an approved private destination.
"""
import argparse,base64,hashlib,json,os,sqlite3,subprocess,sys,tempfile,uuid,gzip
from datetime import datetime,timezone
from pathlib import Path

def canon(x):
    return json.dumps(x,sort_keys=True,separators=(",",":"),ensure_ascii=True,default=str).encode()
def sha(x):return hashlib.sha256(x).hexdigest()
def now():return datetime.now(timezone.utc).isoformat(timespec="microseconds")
def stage(args):
    out=Path(args.output);out.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(out/"handoff-index.sqlite3")
    db.execute("create table if not exists versions(key text,sha text,batch text,primary key(key,sha))")
    db.execute("create table if not exists current(key text primary key,sha text)")
    db.execute("create table if not exists batches(id text primary key,at text,sha text,count integer)")
    db.commit()
    db.execute("begin immediate")
    known=dict(db.execute("select key,sha from current where key like 'render/%'"))
    config=dict(root=args.archive_root,known=known)
    remote=Path(__file__).with_name("surface_hw_remote_export_v1.py").read_text(encoding="utf8")
    source=("_REMOTE_CONFIG="+repr(config)+"\n"+remote).encode()
    cmd=["ssh","-C","-i",args.identity,"-o","IdentitiesOnly=yes","-o","BatchMode=yes",
         "-o","StrictHostKeyChecking=yes","-o","UserKnownHostsFile="+args.known_hosts,
         "-o","GlobalKnownHostsFile=NUL",args.target,"python","-B","-"]
    if args.target.startswith("-") or "@" not in args.target:raise ValueError("target")
    batch=str(uuid.uuid4());stamp=now();count=0
    fd,tmp=tempfile.mkstemp(prefix="stage-",dir=out);os.close(fd)
    remote_tmp=Path(tmp+".remote")
    try:
        with remote_tmp.open("wb") as f:
            proc=subprocess.run(cmd,input=source,stdout=f,stderr=subprocess.PIPE,timeout=600)
        if proc.returncode:raise RuntimeError("private SSH read failed")
        def append(z,key,value):
            nonlocal count
            h=sha(canon(value))
            old=db.execute("select sha from current where key=?",(key,)).fetchone()
            if old and old[0]==h:return
            row=dict(key=key,sha256=h,captured_at=now(),value=value)
            z.write(canon(row)+b"\n")
            db.execute("insert or ignore into versions values (?,?,?)",(key,h,batch))
            db.execute("insert into current values (?,?) on conflict(key) do update set sha=excluded.sha",(key,h))
            count+=1
        with gzip.open(tmp,"wb") as z:
            with remote_tmp.open("rb") as f:
                for line in f:
                    r=json.loads(line)
                    if sha(canon(r["value"]))!=r["sha256"]:raise ValueError("remote hash")
                    append(z,r["key"],r["value"])
            src=sqlite3.connect(Path(args.surface_db).resolve().as_uri()+"?mode=ro",uri=True)
            src.row_factory=sqlite3.Row;src.execute("pragma query_only=on");src.execute("begin")
            tables={"events":("event_id",),"tracking":("trade_day","symbol"),
                "observations":("symbol","day","serial","revision"),
                "flow_raw_quotes":("symbol","market_at","observed_at"),
                "surface_minute_provisional":("symbol","minute","observed"),
                "minute_proofs":("symbol","minute","observed"),
                "minute_results":("symbol","minute","cutoff"),
                "flow_group_chart":("symbol","minute","cutoff"),
                "flow_trends":("symbol","minute","cutoff"),
                "flow_live_quotes":("day","symbol","observed_at")}
            try:
                for table,keys in tables.items():
                    for row in src.execute("select * from "+table):
                        r=dict(row);ident=sha(canon([r[k] for k in keys]))
                        append(z,"surface/"+table+"/"+ident,r)
            finally:src.close()
        if not count:
            db.rollback();Path(tmp).unlink();return dict(status="NO_CHANGES",count=0)
        digest=hashlib.sha256()
        with open(tmp,"rb") as f:
            for chunk in iter(lambda:f.read(1048576),b""):digest.update(chunk)
        final=out/(batch+".jsonl.gz");os.replace(tmp,final)
        h=digest.hexdigest()
        db.execute("insert into batches values (?,?,?,?)",(batch,stamp,h,count))
        manifest=dict(schema="surface-hw-handoff.v1",batch=batch,captured_at=stamp,
                      sha256=h,count=count,file=final.name,available_at=now(),delivery="STAGED_PRIVATE")
        with (out/(batch+".manifest.json")).open("xb") as f:f.write(canon(manifest))
        db.commit()
        return dict(status="STAGED_PRIVATE",count=count,sha256=h)
    except BaseException:
        db.rollback();raise
    finally:
        db.close();Path(tmp).unlink(missing_ok=True);remote_tmp.unlink(missing_ok=True)
if __name__=="__main__":
    p=argparse.ArgumentParser()
    for k in ("target","identity","known-hosts","surface-db","output","archive-root"):p.add_argument("--"+k,required=True)
    p.add_argument("--authorize-private-stage",action="store_true",required=True)
    a=p.parse_args()
    try:print(json.dumps(stage(a)))
    except Exception as exc:
        print("STAGE_BLOCKED "+type(exc).__name__,file=sys.stderr);sys.exit(1)
