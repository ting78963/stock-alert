"""Read-only compatibility snapshot for the HW dashboard contract."""
import argparse,json,sqlite3
from pathlib import Path
from engine import ACCOUNTS,digest
from governance_v1 import utcnow,require
from contract_v1 import envelope

def snapshot(path,timeline,heartbeat=None,clock=utcnow):
    db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory=sqlite3.Row;db.execute("PRAGMA query_only=ON")
    try:
        cfg=dict(db.execute("SELECT id,payload FROM dot_config"))
        meta=json.loads(cfg.get("timeline","{}"))
        require((meta.get("type")=="FORWARD")== (timeline=="forward"),"timeline mismatch")
        require(timeline in ("forward","history"),"timeline")
        accounts={};positions=[];equity=[];decisions=[];rejections=[];trades=[];candidates=[];versions=[]
        dates=[];times=[];seen_candidates=set()
        for a in ACCOUNTS:
            cap=db.execute("SELECT capital_cents FROM paper_accounts WHERE account=?",(a,)).fetchone()[0]
            marks=list(db.execute("SELECT day,payload FROM dot_marks WHERE account=? ORDER BY day",(a,)))
            latest=json.loads(marks[-1]["payload"]) if marks else {}
            accounts[a]=dict(account=a,initial_cents=cap,cash_cents=latest.get("cash_cents",cap),
                equity_cents=latest.get("equity_cents"),realized_cents=latest.get("realized_cents"),
                status="MARKED" if marks else "AWAITING_MARKET",trade_day=marks[-1]["day"] if marks else None)
            for m in marks:
                v=json.loads(m["payload"]);day=m["day"];dates.append(day)
                val=v.get("equity_cents")
                equity.append(dict(account=a,day=day,equity_cents=val,
                    return_pct=None if val is None or not cap else (val/cap-1)*100))
            for p in latest.get("positions",[]):positions.append(dict(account=a,**p))
        results={ (r["account"],r["id"]):dict(r) for r in db.execute("SELECT * FROM paper_results") }
        for r in db.execute("SELECT * FROM paper_decisions ORDER BY at,id"):
            v=dict(r);v["intent"]=json.loads(v["intent"]);v["evidence"]=json.loads(v["evidence"])
            a=v["account"];res=results.get((a,v["id"]))
            v["result_status"]=res["status"] if res else "PENDING"
            decisions.append(v);times.append(v["at"])
            signal=v["evidence"].get("signal_id")
            if signal and (a,signal) not in seen_candidates:
                candidates.append(dict(account=a,symbol=v["symbol"],decision_id=v["id"],
                    at=v["at"],signal_id=signal,action=v["action"]))
                seen_candidates.add((a,signal))
            if v["action"]=="SKIP" or v["result_status"] in ("NO_TRADE","UNKNOWN_OR_UNFILLED"):
                rejections.append(dict(account=a,symbol=v["symbol"],at=v["at"],
                    reason=v["intent"].get("reason"),status=v["result_status"]))
            if res and res["status"]=="SIMULATED_FILL":
                trades.append(dict(account=a,id=v["id"],at=res["at"],action=v["action"],symbol=v["symbol"],
                                   detail=json.loads(res["detail"])))
        for r in db.execute("SELECT * FROM dot_versions ORDER BY at"):
            v=dict(r);v["payload"]=json.loads(v["payload"]);versions.append(v)
        messages=[dict(account=r["account"],at=r["at"],author=r["author"],payload=json.loads(r["payload"]))
            for r in db.execute("SELECT * FROM dot_discussion ORDER BY seq")]
        cf=[dict(account=r["account"],at=r["at"],kind=r["kind"],payload=json.loads(r["payload"]))
            for r in db.execute("SELECT * FROM dot_journal WHERE kind IN ('rotation_review','counterfactual') ORDER BY seq")]
        now=clock()
        return dict(schema="dot.dashboard.v1",timeline=timeline,as_of=now,
            market_time=max(times) if times else None,trade_day=max(dates) if dates else None,
            heartbeat_at=(heartbeat or {}).get("at"),accounts=accounts,equity=equity,
            version_segments=versions,positions=positions,trades=trades,decisions=decisions,
            candidates=candidates,rejections=rejections,
            unknowns=[r for r in rejections if r["status"]=="UNKNOWN_OR_UNFILLED"],
            counterfactuals=cf,messages=messages,
            hypotheses=[],cases=[],versions=versions,
            missing=dict(unknown="No execution proof implies no simulated fill",
                         briefing="UNKNOWN unless archived before open",
                         quotes="UNKNOWN without executable odd-lot evidence"))
    finally:db.close()

def wrap(d,clock=utcnow):
    return envelope(timeline="FORWARD" if d["timeline"]=="forward" else "HISTORICAL",
        account="A2",kind="dashboard",source_id="dashboard:"+d["timeline"],revision=digest(d),
        occurred_at=d["as_of"],available_at=d["as_of"],scope="BRIEF",
        payload=dict(kind="DOT_DASHBOARD_V1",payload=d),clock=clock)

def main():
    p=argparse.ArgumentParser();p.add_argument("--forward",required=True);p.add_argument("--history",required=True)
    p.add_argument("--heartbeat");a=p.parse_args()
    hb=json.loads(Path(a.heartbeat).read_text(encoding="utf-8-sig")) if a.heartbeat else None
    print(json.dumps([wrap(snapshot(a.forward,"forward",hb)),wrap(snapshot(a.history,"history"))],
                     ensure_ascii=True,separators=(",",":")))
if __name__=="__main__":main()
