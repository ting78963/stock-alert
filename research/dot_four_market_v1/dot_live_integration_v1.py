"""Opt-in DOT live adapter. Existing scheduled tasks are never changed by this tool."""
import argparse,hashlib,json,sqlite3,sys,time
from datetime import datetime,timedelta
from pathlib import Path
from engine import TZ,at,canon,digest,ts
from governance_v1 import require,utcnow
from recognition_history_v1 import HistoryReader
from decision_dispatch_v1 import Dispatch
from gated_tick_candidate_v1 import tick_gated
from ai_research_runner_v1 import run,quota_policy
import two_account_live_gate_v1 as cutover

def read_only(path):
    db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
    db.execute("pragma query_only=on")
    return db

def sessions(ledger):
    db=read_only(ledger)
    try:return [r[0] for r in db.execute("select day from forward_sessions order by day")]
    finally:db.close()

def outcomes(path,now):
    if not path or not Path(path).is_file():return {}
    d=json.loads(Path(path).read_text(encoding="utf8"))
    require(d.get("schema")=="dot.verified-outcomes.v1" and d.get("source_ref")
            and ts(d["verified_at"])<=ts(now),"verified outcome source")
    body={k:v for k,v in d.items() if k!="sha256"}
    require(digest(body)==d["sha256"],"outcome manifest hash")
    rows={}
    for r in d["rows"]:
        require(r.get("signal_id") and r.get("symbol") and r.get("horizon") in (3,7,15)
                and r.get("source_ref") and r.get("version") and r.get("sha256")
                and ts(r["available_at"])<=ts(d["verified_at"]),"outcome evidence")
        key=(r["signal_id"],r["symbol"],r["horizon"])
        require(key not in rows,"duplicate outcome");rows[key]=r
    return rows

def audit(a):
    now=utcnow();days=sessions(a.ledger)
    day=datetime.fromisoformat(now).astimezone(TZ).date().isoformat()
    inputs=Path(a.inputs)
    db=read_only(a.ledger)
    try:
        counts=dict(db.execute("select status,count(*) from paper_results group by status"))
        decisions=dict(db.execute("select action,count(*) from paper_decisions group by action"))
    finally:db.close()
    quota=json.loads(Path(a.quota).read_text(encoding="utf8")) if a.quota and Path(a.quota).is_file() else None
    return dict(at=now,verified_session=day in days,inputs={n:(inputs/n).is_file()
        for n in ("bars.json","index.json","briefs.json","proofs.json","proxy_status.json")},
        quota=quota_policy(quota,"intraday"),results=counts,decisions=decisions,
        live_task_modified=False)

FILES=("dot_live_integration_v1.py","recognition_history_v1.py","recognition_history_gate_v1.py",
       "ai_trade_gate_v1.py","decision_dispatch_v1.py","gated_tick_candidate_v1.py",
       "industry_research_v1.py","industry_discovery_v1.py","industry_context_v1.py","surface_price_proxy_v1.py","ai_research_runner_v1.py")
def code_hashes():
    root=Path(__file__).parent
    return {n:hashlib.sha256((root/n).read_bytes()).hexdigest() for n in FILES}
def config(a):
    return {k:str(Path(getattr(a,k)).resolve()) for k in
        ("ledger","surface_db","inputs","manifest","dispatch","usage","cache","quota","outcomes","industry")} | {
            "decision_seconds":a.decision_seconds}
def seal(a):
    days=sessions(a.ledger);now=utcnow()
    require(a.effective_day in days and now<at(a.effective_day,"09:00:00"),"preopen seal required")
    cutover.two.verify_seal(a.manifest)
    b=dict(schema="dot-live-adapter.v1",created_at=now,effective_day=a.effective_day,
           config=config(a),code=code_hashes(),
           policy_sha256=hashlib.sha256(Path(a.manifest).read_bytes()).hexdigest())
    with Path(a.adapter_seal).open("x",encoding="utf8") as f:json.dump(dict(body=b,sha256=digest(b)),f)
def watch(a):
    require(a.authorize_ai and 1<=a.decision_seconds<=180,"explicit authorization and deadline")
    d=json.loads(Path(a.adapter_seal).read_text(encoding="utf8"));b=d["body"]
    require(d["sha256"]==digest(b) and b["code"]==code_hashes() and b["config"]==config(a)
            and b["policy_sha256"]==hashlib.sha256(Path(a.manifest).read_bytes()).hexdigest()
            and b["created_at"]<at(b["effective_day"],"09:00:00"),"adapter seal mismatch")
    cutover.install(Path(a.manifest).with_name("two-account-cutover-v1.json"),a.manifest)
    cutover.two.verify_seal(a.manifest)
    import forward
    days=sorted(set(forward.calendar_2026("2026-01-01")["days"]+sessions(a.ledger)))
    from industry_context_v1 import IndustryReader
    industry=IndustryReader(a.industry)
    reader=HistoryReader(a.surface_db,a.cache,days)
    dispatch=Dispatch(a.dispatch)
    def runner(ctx,category,usage_path,**kw):
        q=json.loads(Path(a.quota).read_text(encoding="utf8"))
        require(quota_policy(q,category)=="ALLOW","verified quota required")
        return run(ctx,category,usage_path,quota=q,**kw)
    def deadline(account,signal,t):
        start=datetime.fromisoformat(ts(signal["received_at"]))
        return min(ts(start+timedelta(seconds=a.decision_seconds)),at(signal["day"],"13:30:00"))
    def outcome(sid,sym,h,day,now):
        r=outcomes(a.outcomes,now).get((sid,sym,h))
        return r if r and r.get("day")==day else None
    try:
        while True:
            require(utcnow()>=b["created_at"],"clock before seal")
            day=datetime.fromisoformat(utcnow()).astimezone(TZ).date().isoformat()
            if day>=b["effective_day"]:
                tick_gated(a.ledger,a.surface_db,a.inputs,dispatch,deadline,a.usage,20000,
                           runner,history_provider=reader,outcome_provider=outcome,industry_provider=industry)
            if not a.watch:break
            time.sleep(30)
    finally:dispatch.close()

def main():
    p=argparse.ArgumentParser()
    p.add_argument("mode",choices=("audit","seal","run"))
    for k in ("ledger","surface-db","inputs","manifest","dispatch","usage","cache","quota","outcomes","industry","adapter-seal"):
        p.add_argument("--"+k,default="")
    p.add_argument("--effective-day");p.add_argument("--decision-seconds",type=int,default=0)
    p.add_argument("--authorize-ai",action="store_true");p.add_argument("--watch",action="store_true")
    a=p.parse_args()
    if a.mode=="audit":print(canon(audit(a)))
    elif a.mode=="seal":seal(a)
    else:watch(a)
if __name__=="__main__":main()
