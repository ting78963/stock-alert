"""Read-only ledger projection and idempotent outbox delivery."""
import argparse,json,sqlite3,os,re,urllib.request,urllib.parse,urllib.error
from pathlib import Path
from engine import ACCOUNTS,canon,digest,ts
from contract_v1 import Store,envelope,verify
from governance_v1 import utcnow,require

def project(ledger,outbox,timeline,clock=utcnow):
    require(timeline in ("HISTORICAL","FORWARD"),"timeline")
    db=sqlite3.connect(Path(ledger).resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory=sqlite3.Row;db.execute("PRAGMA query_only=ON")
    out=Store(outbox,"PUBLISHER",clock)
    count=0
    try:
        cfg={}
        for r in db.execute("SELECT id,payload FROM dot_config"):
            try:cfg[r["id"]]=json.loads(r["payload"])
            except json.JSONDecodeError:cfg[r["id"]]=r["payload"]
        if timeline=="FORWARD":require(cfg.get("timeline",{}).get("type")=="FORWARD","not a forward ledger")
        else:require(cfg.get("timeline",{}).get("type")!="FORWARD","not a historical ledger")
        origin=digest([cfg.get("created_at"),cfg.get("timeline",{}).get("seal"),timeline])
        def emit(a,kind,source,payload,occurred):
            nonlocal count
            if a not in ACCOUNTS:return
            rev=digest(payload);source=origin+":"+source
            ident=digest([timeline,a,kind,source,rev])
            if out.db.execute("SELECT 1 FROM events WHERE id=?",(ident,)).fetchone():return
            now=clock()
            e=envelope(timeline=timeline,account=a,kind=kind,source_id=source,revision=rev,
                occurred_at=occurred or now,available_at=now,scope="BRIEF" if a.endswith("2") else "PUBLIC",
                payload=payload,clock=clock)
            out.append(e);count+=1
        for r in db.execute("SELECT account,id,at,symbol,action,shares,intent,evidence FROM paper_decisions ORDER BY at,id"):
            v=dict(r);v["intent"]=json.loads(v["intent"]);v["evidence"]=json.loads(v["evidence"])
            emit(v["account"],"decision","decision:"+v["id"],v,v["at"])
        for r in db.execute("SELECT account,id,at,status,detail FROM paper_results ORDER BY at,id"):
            v=dict(r);v["detail"]=json.loads(v["detail"])
            emit(v["account"],"trade" if v["status"]=="SIMULATED_FILL" else "decision","result:"+v["id"],v,v["at"])
        for r in db.execute("SELECT account,day,payload FROM dot_marks ORDER BY day,account"):
            v=json.loads(r["payload"]);a=r["account"]
            emit(a,"summary","mark:"+r["day"],dict(day=r["day"],**v),None)
            for pos in v.get("positions",[]):
                emit(a,"position","mark:"+r["day"]+":"+pos["symbol"],dict(day=r["day"],**pos),None)
        for r in db.execute("SELECT account,version,at,payload FROM dot_versions ORDER BY at"):
            emit(r["account"],"strategy","version:"+r["version"],dict(version=r["version"],rules=json.loads(r["payload"])),r["at"])
        for r in db.execute("SELECT seq,account,at,author,payload FROM dot_discussion ORDER BY seq"):
            emit(r["account"],"discussion","discussion:"+str(r["seq"]),
                 dict(author=r["author"],message=json.loads(r["payload"])),r["at"])
        return count
    finally:db.close();out.close()

def project_governance(root,outbox,clock=utcnow):
    root=Path(root);out=Store(outbox,"PUBLISHER",clock);count=0
    mapping={"hypothesis":"hypothesis","validation":"validation","knowledge":"knowledge","case":"case",
             "promotion":"strategy","approval":"strategy","message":"discussion","reservation":"discussion",
             "discussion_close":"discussion","artifact":"knowledge"}
    try:
        for timeline in ("HISTORICAL","FORWARD"):
            for account in ACCOUNTS:
                path=root/timeline/(account+".sqlite3")
                if not path.exists():continue
                db=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)
                try:
                    for ident,kind,when,raw in db.execute("SELECT id,kind,at,payload FROM records ORDER BY seq"):
                        if kind not in mapping:continue
                        payload=json.loads(raw);rev=digest(payload);source="governance:"+ident
                        key=digest([timeline,account,mapping[kind],source,rev])
                        if out.db.execute("SELECT 1 FROM events WHERE id=?",(key,)).fetchone():continue
                        now=clock()
                        e=envelope(timeline=timeline,account=account,kind=mapping[kind],source_id=source,
                            revision=rev,occurred_at=when,available_at=now,
                            scope="BRIEF" if account.endswith("2") else "PUBLIC",
                            payload=dict(record_type=kind,record=payload),clock=clock)
                        out.append(e);count+=1
                finally:db.close()
        return count
    finally:out.close()

def deliver(outbox,transport,clock=utcnow):
    out=Store(outbox,"PUBLISHER",clock)
    try:
        n=0
        for e in out.pending():
            receipt=transport.put_readback(e)
            out.ack(receipt);n+=1
        return n
    finally:out.close()

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        raise RuntimeError("Supabase redirects denied")

class SupabaseTransport:
    """Opt-in user-JWT transport. Never uses service-role credentials."""
    def __init__(self,url,public_key,user_jwt):
        require(re.fullmatch(r"https://[a-z0-9]+[.]supabase[.]co",url) and public_key and user_jwt,"private configuration required")
        self.url=url+"/rest/v1/dot_projection_v1";self.headers={"apikey":public_key,
            "Authorization":"Bearer "+user_jwt,"Content-Type":"application/json"}
    def request(self,url,data=None):
        h=dict(self.headers)
        if data is not None:h["Prefer"]="resolution=ignore-duplicates,return=minimal"
        req=urllib.request.Request(url,data=None if data is None else canon(data).encode(),headers=h)
        try:
            with urllib.request.build_opener(NoRedirect).open(req,timeout=15) as r:return r.read()
        except urllib.error.HTTPError as e:
            code=e.code
            try:
                detail=json.loads(e.read(4096)).get("code","")
                detail=detail if re.fullmatch(r"[A-Za-z0-9_]{1,24}",str(detail)) else ""
            except Exception:detail=""
            finally:e.close()
            raise RuntimeError("SUPABASE_HTTP_"+str(code)+"_"+str(detail)) from None
        except (OSError,urllib.error.URLError):
            raise RuntimeError("Supabase transport failed; pending remains unacknowledged") from None
    def put_readback(self,e):
        verify(e)
        import time
        data=dict(id=e["id"],sha256=e["sha256"],body=e,
                  timeline=e["timeline"],account=e["account"],scope=e["scope"])
        for attempt in range(3):
            try:
                self.request(self.url+"?on_conflict=id",data)
                break
            except RuntimeError as exc:
                # A bounded retry allows a slightly faster local clock to meet
                # the server's available_at constraint. Persistent errors stay pending.
                if str(exc)!="SUPABASE_HTTP_400_23514" or attempt==2:raise
                time.sleep(2*(attempt+1))
        query=urllib.parse.urlencode({"id":"eq."+e["id"],"select":"id,sha256,body"})
        rows=json.loads(self.request(self.url+"?"+query))
        require(len(rows)==1 and rows[0]["sha256"]==e["sha256"] and rows[0]["body"]==e,"cloud readback mismatch")
        verify(rows[0]["body"])
        return dict(id=e["id"],sha256=e["sha256"])

def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest="cmd",required=True)
    q=sub.add_parser("project");q.add_argument("--ledger",required=True);q.add_argument("--outbox",required=True)
    q.add_argument("--timeline",choices=["HISTORICAL","FORWARD"],required=True)
    q=sub.add_parser("publish");q.add_argument("--outbox",required=True);q.add_argument("--authorize-cloud-write",action="store_true",required=True)
    a=p.parse_args()
    if a.cmd=="project":print(project(a.ledger,a.outbox,a.timeline))
    else:
        t=SupabaseTransport(os.environ["DOT_SUPABASE_URL"],os.environ["DOT_SUPABASE_PUBLIC_KEY"],os.environ["DOT_PUBLISHER_JWT"])
        print(deliver(a.outbox,t))
if __name__=="__main__":main()
