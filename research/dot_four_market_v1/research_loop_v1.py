"""Research-only projection heartbeat and reflection queue. No AI or production writes."""
import argparse,json,sqlite3,os
from pathlib import Path
from engine import canon,digest,ts
from governance_v1 import utcnow,require
from project_v1 import project,project_governance,deliver,SupabaseTransport

def cycle(ledger,root,clock=utcnow):
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    count=project(ledger,root/"dot-outbox-v1.sqlite3","FORWARD",clock)
    count+=project_governance(root/"governance",root/"dot-outbox-v1.sqlite3",clock)
    db=sqlite3.connect(Path(ledger).resolve().as_uri()+"?mode=ro",uri=True)
    db.execute("PRAGMA query_only=ON")
    try:
        days=[r[0] for r in db.execute("SELECT DISTINCT day FROM dot_marks ORDER BY day")]
        events=db.execute("SELECT COUNT(*) FROM paper_results WHERE status='SIMULATED_FILL'").fetchone()[0]
    finally:db.close()
    q=sqlite3.connect(root/"reflection-queue.sqlite3")
    try:
        q.execute("CREATE TABLE IF NOT EXISTS triggers(id TEXT PRIMARY KEY,at TEXT,payload TEXT)")
        for op in ("UPDATE","DELETE"):
            q.execute(f"CREATE TRIGGER IF NOT EXISTS immutable_{op} BEFORE {op} ON triggers BEGIN SELECT RAISE(ABORT,'append only'); END")
        for n in range(5,len(days)+1,5):
            payload=dict(reason="five_session_reflection",through=days[n-1],timeline="FORWARD",
                         ai_status="BLOCKED_NO_AUTHORIZED_RUNNER")
            q.execute("INSERT OR IGNORE INTO triggers VALUES (?,?,?)",(digest(payload),clock(),canon(payload)))
        q.commit()
        queued=q.execute("SELECT COUNT(*) FROM triggers").fetchone()[0]
    finally:q.close()
    status=dict(at=clock(),timeline="FORWARD",projected_new=count,closed_sessions=len(days),
                simulated_fills=events,reflection_triggers=queued,cloud="NOT_ATTEMPTED",
                ai="BLOCKED_NO_AUTHORIZED_RUNNER")
    tmp=root/"projection-heartbeat.tmp";tmp.write_text(canon(status),encoding="utf8")
    os.replace(tmp,root/"projection-heartbeat.json")
    return status

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ledger",required=True);p.add_argument("--root",required=True)
    p.add_argument("--authorize-cloud-write",action="store_true")
    a=p.parse_args();status=cycle(a.ledger,a.root)
    if a.authorize_cloud_write:
        t=SupabaseTransport(os.environ["DOT_SUPABASE_URL"],os.environ["DOT_SUPABASE_PUBLIC_KEY"],os.environ["DOT_PUBLISHER_JWT"])
        status["delivered"]=deliver(Path(a.root)/"dot-outbox-v1.sqlite3",t)
        status["cloud"]="READBACK_OK"
        tmp=Path(a.root)/"projection-heartbeat.tmp";tmp.write_text(canon(status),encoding="utf8")
        os.replace(tmp,Path(a.root)/"projection-heartbeat.json")
    print(canon(status))
if __name__=="__main__":main()
