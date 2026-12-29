"""Opt-in Surface dashboard publisher using the existing current-user DPAPI profile."""
import argparse,json,sys,time,zoneinfo,urllib.error,urllib.request
from datetime import timedelta,timezone
from pathlib import Path
from two_account_dashboard_v1 import snapshot
from contract_v1 import Store,envelope
from engine import digest,canon
from governance_v1 import utcnow
from project_v1 import deliver,SupabaseTransport
from research_loop_v1 import cycle
from hamilton_inbox_v1 import receive

def session_from_profile(root):
    # Existing Windows installation may lack the optional IANA database.
    original=zoneinfo.ZoneInfo
    try:
        try:original("Asia/Taipei")
        except zoneinfo.ZoneInfoNotFoundError:
            zoneinfo.ZoneInfo=lambda key:timezone(timedelta(hours=8)) if key=="Asia/Taipei" else original(key)
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
        from money_flow_surface_agent_v1 import load
        from money_flow_auth_v1 import TokenHTTP,Session
        cfg,pw=load(Path(root))
        http=TokenHTTP(cfg["URL"],cfg["PUBLISHABLE_KEY"])
        auth=Session(http,http.issuer,cfg["UID"],cfg["EMAIL"],lambda:pw)
        return cfg,auth
    finally:zoneinfo.ZoneInfo=original

def stage(root,forward,history,heartbeat):
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    hb=json.loads(Path(heartbeat).read_text(encoding="utf-8-sig")) if Path(heartbeat).exists() else None
    out=Store(root/"dashboard-outbox-v1.sqlite3","PUBLISHER")
    try:
        count=0
        for path,line,beat in ((forward,"forward",hb),(history,"history",None)):
            d=snapshot(path,line,beat)
            # Reuse identical content on retry; heartbeat is part of forward content.
            content={k:v for k,v in d.items() if k!="as_of"}
            rev=digest(content);timeline="FORWARD" if line=="forward" else "HISTORICAL"
            source="dashboard:"+line
            ident=digest([timeline,"A2","dashboard",source,rev])
            if out.db.execute("SELECT 1 FROM events WHERE id=?",(ident,)).fetchone():continue
            e=envelope(timeline=timeline,account="A2",kind="dashboard",source_id=source,revision=rev,
                occurred_at=d["as_of"],available_at=d["as_of"],scope="BRIEF",
                payload=dict(kind="DOT_DASHBOARD_V1",payload=d))
            out.append(e);count+=1
        return count
    finally:out.close()

def denied_delete(transport):
    # Nonexistent ID ensures no row is affected even if a policy is misconfigured.
    req=urllib.request.Request(transport.url+"?id=eq."+"0"*64,method="DELETE",headers=transport.headers)
    from project_v1 import NoRedirect
    try:
        with urllib.request.build_opener(NoRedirect).open(req,timeout=15):pass
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (401,403):return True
        raise RuntimeError("permission probe unexpected status") from None
    except OSError:raise RuntimeError("permission probe transport failed") from None
    raise RuntimeError("delete unexpectedly permitted")

def run(a,session):
    cfg,auth=session
    token=auth()
    t=SupabaseTransport(cfg["URL"],cfg["PUBLISHABLE_KEY"],token)
    try:
        received=receive(a.root,t)
        inbox_status="RECEIPT_CHECK_OK"
    except Exception as exc:
        # Inbox failure must not interrupt independent dashboard publication.
        received=None
        inbox_status="BLOCKED_"+type(exc).__name__
    cycle(a.forward,a.root)
    staged=stage(a.root,a.forward,a.history,a.heartbeat)
    sent=deliver(Path(a.root)/"dashboard-outbox-v1.sqlite3",t)
    probe=denied_delete(t) if a.probe else None
    repeat_ok=None
    if a.probe:
        import sqlite3
        db=sqlite3.connect(Path(a.root)/"dashboard-outbox-v1.sqlite3")
        try:
            row=db.execute("SELECT body FROM events ORDER BY rowid DESC LIMIT 1").fetchone()
            if row:
                e=json.loads(row[0])
                repeat_ok=t.put_readback(e)==t.put_readback(e)
        finally:db.close()
    return dict(at=utcnow(),staged=staged,inbox_received=received,inbox_status=inbox_status,acknowledged=sent,delete_denied=probe,
                repeat_readback=repeat_ok,status="READBACK_OK")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    for key in ("root","profile","forward","history","heartbeat"):p.add_argument("--"+key,required=True)
    p.add_argument("--authorize-cloud-write",action="store_true",required=True)
    p.add_argument("--probe",action="store_true");p.add_argument("--watch",action="store_true")
    a=p.parse_args();session=None
    while True:
        try:
            if session is None:session=session_from_profile(a.profile)
            status=run(a,session)
        except Exception as e:
            session=None
            msg=str(e)
            import re
            reason=msg if re.fullmatch(r"SUPABASE_HTTP_[0-9]{3}_[A-Za-z0-9_]{0,24}",msg) else type(e).__name__
            status=dict(at=utcnow(),status="BLOCKED",reason=reason)
            if not a.watch:
                print(canon(status));return 1
        path=Path(a.root)/"dashboard-sync-status.json";path.parent.mkdir(parents=True,exist_ok=True)
        tmp=path.with_suffix(".tmp");tmp.write_text(canon(status),encoding="utf8");tmp.replace(path)
        if not a.watch:print(canon(status));return 0
        time.sleep(300)
if __name__=="__main__":sys.exit(main())
