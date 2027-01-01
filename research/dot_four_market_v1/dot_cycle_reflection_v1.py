"""Run due five-session reviews using the existing reflection journal and budget.

Invoke only from the existing post-close research workflow after authorization.
No ledger writes. A failed or interrupted attempt remains reserved and is not retried.
"""
import argparse,json,sqlite3,sys
from pathlib import Path
from engine import at,ts,digest,canon
from governance_v1 import require,utcnow
from autonomous_research_v1 import reflect
from ai_research_runner_v1 import run,quota_policy
from dot_live_integration_v1 import read_only

def due_contexts(ledger,queue,now):
    q=read_only(queue);db=read_only(ledger)
    try:
        triggers=[json.loads(r[0]) for r in q.execute("select payload from triggers order by at")]
        out=[]
        for trigger in triggers:
            through=trigger.get("through")
            if not through or ts(now)<at(through,"13:30:00"):continue
            days=[r[0] for r in db.execute("select distinct day from dot_marks where day<=? order by day",(through,))]
            if len(days)<5 or days[-1]!=through:continue
            start=days[-5]
            for account in ("A2","B2"):
                decisions=[];results=[]
                for ident,t,symbol,action,intent in db.execute(
                    "select id,at,symbol,action,intent from paper_decisions "
                    "where account=? and at>=? and at<=? order by at,id",
                    (account,at(start,"09:00:00"),at(through,"13:30:00"))):
                    decisions.append(dict(id=ident,at=t,symbol=symbol,action=action,intent=json.loads(intent)))
                    for rt,status,detail in db.execute("select at,status,detail from paper_results "
                        "where account=? and id=? and at<=? order by at",(account,ident,at(through,"13:30:00"))):
                        results.append(dict(id=ident,at=rt,status=status,detail=json.loads(detail)))
                if not decisions:continue
                out.append(dict(account=account,timeline="FORWARD",event_id="cycle:"+through,
                    available_at=ts(now),task="RETROSPECTIVE_REFLECTION",
                    decision=dict(through=through,decisions=decisions),results=results,
                    instruction="Review only this account's five-session decisions. Propose a falsifiable "
                    "hypothesis, counterexample and evidence gaps. Do not revise trades."))
        return out
    finally:q.close();db.close()

def review(ledger,queue,journal,usage,quota,runner=run):
    now=utcnow();q=json.loads(Path(quota).read_text(encoding="utf8"))
    require(quota_policy(q,"reflection")=="ALLOW","verified quota required")
    done=0;skipped=0
    for ctx in due_contexts(ledger,queue,now):
        key=digest(["cycle-v1",ctx["timeline"],ctx["account"],ctx["event_id"],ctx["decision"],ctx["results"]])
        if Path(journal).is_file():
            db=read_only(journal)
            try:old=db.execute("select 1 from records where id=? and stage='START'",(key,)).fetchone()
            finally:db.close()
            if old:skipped+=1;continue
        def bounded(context,category,path,**kw):
            fresh=json.loads(Path(quota).read_text(encoding="utf8"))
            require(quota_policy(fresh,category)=="ALLOW","verified quota required")
            return runner(context,category,path,quota=fresh,**kw)
        reflect(ctx,journal,usage,runner=bounded,attempt_version="cycle-v1")
        done+=1
    return dict(completed=done,already_attempted=skipped)

if __name__=="__main__":
    p=argparse.ArgumentParser()
    for k in ("ledger","queue","journal","usage","quota"):p.add_argument("--"+k,required=True)
    p.add_argument("--authorize-ai",action="store_true",required=True)
    a=p.parse_args()
    try:print(canon(review(a.ledger,a.queue,a.journal,a.usage,a.quota)))
    except Exception as exc:print("REVIEW_BLOCKED "+type(exc).__name__,file=sys.stderr);sys.exit(1)
