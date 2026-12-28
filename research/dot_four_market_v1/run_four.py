"""Offline virtual clock. Inputs are local; never calls a market or broker API."""
import argparse
import heapq
import itertools
import json
import sqlite3
from collections import Counter
from pathlib import Path
from datetime import datetime, timedelta
from engine import ( ACCOUNTS, CAPITAL, COST, TZ, at, ts, cents, canon,
                    digest, brief_view, known_bars, fee, affordable)

from policy_close_v2 import CloseMarket as FourMarket

def local_day(t):
    return datetime.fromisoformat(t).astimezone(TZ).date().isoformat()

def load_surface(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    signals, candidates = [], {}
    try:
        for r in db.execute("SELECT * FROM events WHERE kind='signal' AND source='B' ORDER BY received_at,event_id"):
            try:
                s,p,t = map(ts,(r["signal_at"],r["published_at"],r["received_at"]))
                if not s <= p <= t:
                    continue
                ctx=json.loads(r["context_json"] or "{}")
                px=cents(ctx["recognition_price"]) if ctx.get("recognition_price") else None
                item=dict(id="signal:"+r["event_id"],symbol=r["symbol"],day=r["trade_day"],
                    signal_at=s,published_at=p,received_at=t,price_cents=px,
                    gain_pct=ctx.get("recognition_gain_pct"),name=ctx.get("stock_name","UNKNOWN"),
                    signal_class=ctx.get("signal_class","UNKNOWN"))
                signals.append(item)
                # A print is a candidate only. It cannot prove an odd-lot or unlocked fill.
                for q in db.execute("""SELECT serial,traded,observed,price,shares FROM observations
                    WHERE day=? AND symbol=? AND revision=0 ORDER BY observed,traded,serial""",
                    (item["day"],item["symbol"])):
                    try:
                        market,known=ts(q["traded"]),ts(q["observed"])
                        if t < market <= known < at(item["day"],"13:30:00"):
                            candidates[item["id"]]=dict(serial=q["serial"],market_at=market,
                                available_at=known,price=q["price"],shares=q["shares"],
                                execution_status="UNKNOWN_LOT_AND_LIMIT")
                            break
                    except (ValueError,TypeError):
                        continue
            except (ValueError,TypeError,KeyError):
                continue
    finally:
        db.close()
    return signals,candidates

def force_open(m,a,day,t):
    for sym,qty in sorted(m.state(a)["positions"].items()):
        meta=m.meta[a][sym]
        age=m.days.index(day)-m.days.index(meta["day"])
        if not a.startswith("B") or age<7:continue
        old=m.pending[a].get(sym)
        if old and old["action"]=="SELL" and old["qty"]==qty:
            old["mode"]="OPEN";old["retry"]=True
            continue
        if old:
            m.result(a,old["id"],t,sym,old["action"],0,None,None,"CANCELLED_PRIORITY")
            del m.pending[a][sym]
        ident=f"{a}:open:{day}:{sym}"
        reason="D7 第八交易日開盤強制出場"
        m.record(a,ident,t,sym,"SELL",qty,reason,{"mode":"OPEN","age":age})
        m.pending[a][sym]=dict(id=ident,action="SELL",qty=qty,day=day,decision_at=t,
                              reason=reason,mode="OPEN",retry=True)

def simulate(m,signals,bars,index,briefs,proofs,active=ACCOUNTS,verbose=False,start_after=None):
    queue=[]; seq=itertools.count()
    def push(t,priority,kind,data):
        heapq.heappush(queue,(t,priority,next(seq),kind,data))
    def schedule(a,sym,day,phase,t):
        p=m.pending[a].get(sym)
        if not p:
            return
        # The executor alone sees future evidence. Policies receive it only at available_at.
        choices=[]
        for q in proofs:
            if q.get("symbol")!=sym or q.get("day")!=day or q.get("phase")!=phase:
                continue
            if q.get("action")!=p["action"]:
                continue
            if phase=="D0" and q.get("signal_id")!=p.get("signal_id"):
                continue
            try:
                market,known=ts(q["market_at"]),ts(q["available_at"])
                phase_ok=(at(day,"09:00:00")<=market<at(day,"13:30:00") if phase=="D0"
                          else market==at(day,"09:00:00" if phase=="OPEN" else "13:30:00"))
                if phase_ok and t<market<=known and local_day(market)==day and known<at(day,"23:59:59"):
                    choices.append((market,known,q))
            except (KeyError,ValueError,TypeError):
                pass
        if choices:
            _,known,q=min(choices,key=lambda x:x[:2])
            push(known,0,"execute",(a,sym,p["id"],q))
        else:
            push(at(day,"23:59:58"),0,"execute",(a,sym,p["id"],None))
    byday={d:[] for d in m.days}
    for s in signals:
        if s["day"] in byday:
            byday[s["day"]].append(s)
    for day in m.days:
        if start_after and day<=start_after:continue
        push(at(day,"08:59:00"),1,"open",day)
        for s in byday[day]:
            t=s.get("received_at")
            if t and at(day,"09:00:00")<=t<at(day,"13:30:00"):
                decision_time=ts(datetime.fromisoformat(t)+timedelta(microseconds=1))
                if decision_time<at(day,"13:30:00"):push(decision_time,2,"signal",s)
                else:push(at(day,"13:30:00"),2,"outside",s)
            else:
                push(at(day,"13:30:00"),2,"outside",s)
        push(at(day,"23:59:59"),5,"mark",day)
    while queue:
        t,_,__,kind,p=heapq.heappop(queue)
        day=local_day(t)
        brief=brief_view(briefs.get(day),day,at(day,"08:59:00"))
        if kind=="open":
            for a in active:
                if a.endswith("2") and brief:
                    m.journal(a,t,"brief_archive",briefs[day])
                force_open(m,a,day,t)
                for sym,order in list(m.pending[a].items()):
                    if order.get("mode")=="OPEN" or ":open:" in order["id"]:
                        schedule(a,sym,day,"OPEN",t)
        elif kind=="signal":
            s=p; sym=s["symbol"]
            for a in active:
                if m.plan_entry(a,s,t,known_bars(bars,sym,day,t),brief if a.endswith("2") else None):
                    m.pending[a][sym]["signal_id"]=s["id"]
                    schedule(a,sym,day,"D0",t)
                else:
                    held=m.rotation_review(a,s,t,bars,brief if a.endswith("2") else None)
                    if held:schedule(a,held,day,"D0",t)
        elif kind=="outside":
            for a in active:
                m.record(a,f"{a}:outside:{p['id']}",t,p["symbol"],"SKIP",0,
                         "收件時間不在交易時段",{"signal_id":p["id"]})
        elif kind=="manage":
            for a in active:
                m.manage(a,day,t,bars,index,brief if a.endswith("2") else None)
                for sym,order in list(m.pending[a].items()):
                    if order["day"]==day and order["decision_at"]==t:
                        schedule(a,sym,day,"CLOSE",t)
        elif kind=="execute":
            a,sym,ident,proof=p
            order=m.pending[a].get(sym)
            if order and order["id"]==ident:
                status=m.execute(a,sym,t,proof)
                if status=="SIMULATED_FILL" and order.get("rotation_signal"):
                    signal=order["rotation_signal"]
                    if m.rotation_buy(a,signal,order.get("rotation_brief"),t):
                        schedule(a,signal["symbol"],day,"D0",t)
        elif kind=="mark":
            for a in active:
                state=m.state(a); positions=[]
                for sym,qty in sorted(state["positions"].items()):
                    rows=[b for b in bars if b.get("symbol")==sym and b.get("day")==day
                          and b.get("source_ref") and b.get("available_at")
                          and at(day,"13:30:00")<=ts(b["available_at"])<=t]
                    px=cents(rows[0]["close"]) if len(rows)==1 else None
                    meta=m.meta[a][sym]
                    positions.append(dict(symbol=sym,shares=qty,price_cents=px,
                        value_cents=None if px is None else px*qty,basis_cents=meta["basis"],
                        age=m.days.index(day)-m.days.index(meta["day"]),
                        hold_reason="持有中，依防守與輪動規則管理"))
                value=None if any(x["value_cents"] is None for x in positions) else sum(x["value_cents"] for x in positions)
                mark=dict(cash_cents=state["cash_cents"],positions=positions,
                    equity_cents=None if value is None else state["cash_cents"]+value,
                    invested_cents=value,realized_cents=m.ledgers[a].performance()["realized_net_cents"])
                m.db.execute("INSERT INTO dot_marks VALUES (?,?,?)",(a,day,canon(mark)))
                m.post_close(a,day,t,bars,index,brief if a.endswith("2") else None)
            m.checkpoint(day,t)
    return report(m,active,signals,index,bars,proofs)

def report(m,active,signals,index,bars,proofs):
    result={}; details={}
    names={s["symbol"]:s.get("name","UNKNOWN") for s in signals}
    for a in active:
        rows=list(m.db.execute("""SELECT d.*,r.status,r.detail,r.at AS result_at FROM paper_decisions d
            LEFT JOIN paper_results r ON d.account=r.account AND d.id=r.id WHERE d.account=?
            ORDER BY d.at,d.id""",(a,)))
        marks=[(r[0],json.loads(r[1])) for r in m.db.execute(
            "SELECT day,payload FROM dot_marks WHERE account=? ORDER BY day",(a,))]
        fills=[r for r in rows if r["status"]=="SIMULATED_FILL"]
        gross=sum(json.loads(r["detail"])["price_cents"]*json.loads(r["detail"])["shares"] for r in fills)
        equity=[x["equity_cents"] for _,x in marks if x["equity_cents"] is not None]
        complete=len(equity)==len(marks) and bool(marks)
        peak=CAPITAL; draw=0
        for e in equity:
            peak=max(peak,e); draw=max(draw,(peak-e)/peak)
        pnl=[]; lots={}; holding=[]; used_days=0
        from fractions import Fraction
        from collections import deque
        for r in sorted(fills,key=lambda x:(x["result_at"],x["id"])):
            v=json.loads(r["detail"]); sym=r["symbol"]; qty=v["shares"]; px=v["price_cents"]; f=v["cost_cents"]
            q=lots.setdefault(sym,deque())
            if r["action"]=="BUY":
                q.append([qty,Fraction(px*qty+f,qty),local_day(r["result_at"])])
            else:
                rem=qty; basis=Fraction(0); weighted=0
                while rem and q:
                    n=min(rem,q[0][0]); basis+=n*q[0][1]
                    start=q[0][2]; end=local_day(r["result_at"])
                    if start in m.days and end in m.days:
                        weighted+=n*(m.days.index(end)-m.days.index(start))
                    rem-=n; q[0][0]-=n
                    if not q[0][0]:q.popleft()
                pnl.append(float(px*qty-f-basis)); holding.append(weighted/qty)
        wins=[v for v in pnl if v>0]; losses=[v for v in pnl if v<0]
        last=marks[-1][1] if marks else None
        capital_days=sum(sum(x["basis_cents"] for x in mark["positions"]) for _,mark in marks)
        avg_eq=sum(equity)/len(equity) if complete else None
        final=last["equity_cents"] if last else None
        result[a]=dict(initial_cents=CAPITAL,final_equity_cents=final,
            return_pct=None if final is None else (final/CAPITAL-1)*100,
            realized_cents=m.ledgers[a].performance()["realized_net_cents"],
            unrealized_cents=None if not last or last["equity_cents"] is None else
              sum(x["value_cents"]-x["basis_cents"] for x in last["positions"]),
            win_rate=None if not pnl else len(wins)/len(pnl),
            avg_win_cents=None if not wins else sum(wins)/len(wins),
            avg_loss_cents=None if not losses else sum(losses)/len(losses),
            expectancy_cents=None if not pnl else sum(pnl)/len(pnl),
            max_drawdown_pct=draw*100 if complete else None,
            avg_utilization_pct=None if not complete else 100*sum(x["invested_cents"]/x["equity_cents"] for _,x in marks)/len(marks),
            turnover=None if not avg_eq else gross/avg_eq,
            avg_holding_sessions=None if not holding else sum(holding)/len(holding),
            profit_per_capital_day=None if not capital_days else m.ledgers[a].performance()["realized_net_cents"]/capital_days,
            fills=len(fills),decision_statuses=dict(Counter(r["status"] or "PENDING" for r in rows)),
            market_relative_return=None,market_up_down=None,avoided_or_missed="UNKNOWN",
            concentration=None if not last or not last["equity_cents"] else
              max((x["value_cents"] for x in last["positions"]),default=0)/last["equity_cents"])
        details[a]=[dict(id=r["id"],symbol=r["symbol"],name=names.get(r["symbol"],"UNKNOWN"),
            at=r["at"],action=r["action"],shares=r["shares"],status=r["status"] or "PENDING",
            result_at=r["result_at"],intent=json.loads(r["intent"]),
            result=json.loads(r["detail"]) if r["detail"] else {}) for r in rows]
        from metrics_v2 import extra_metrics, sensitivity, counterfactuals
        result[a].update(extra_metrics(marks,rows))
        result[a]["price_sensitivity"]=sensitivity(m,marks,fills)
        result[a]["incremental_research"]=counterfactuals(m,a,rows,bars)
        yield_data=dict(metrics=result[a],daily=marks,decisions=details[a])
        m.db.execute("INSERT INTO dot_journal(account,at,kind,payload) VALUES (?,?,?,?)",
            (a,at(m.days[-1],"23:59:59"),"round_report",canon(yield_data)))
    m.db.commit()
    # A benchmark requires independently timestamped closes for every session.
    ix={r["day"]:cents(r["close"]) for r in index if r.get("source_ref") and r.get("available_at")
        and ts(r["available_at"])>=at(r["day"],"13:30:00")
        and ts(r["available_at"])<=at(r["day"],"23:59:59")}
    prior=sorted(d for d in ix if d<m.days[0])
    if prior and all(d in ix for d in m.days):
        base=ix[prior[-1]]; total=ix[m.days[-1]]/base-1
        for a in active:
            v=result[a]
            if v["return_pct"] is None:continue
            v["market_relative_return"]=v["return_pct"]-100*total
            up=down=1.0; prev_eq=CAPITAL; prev_ix=base
            marks=[json.loads(r[0]) for r in m.db.execute(
                "SELECT payload FROM dot_marks WHERE account=? ORDER BY day",(a,))]
            for day,mark in zip(m.days,marks):
                eq=mark["equity_cents"]
                if eq is None or prev_eq<=0:break
                change=eq/prev_eq
                if ix[day]>prev_ix:up*=change
                elif ix[day]<prev_ix:down*=change
                prev_eq=eq;prev_ix=ix[day]
            else:v["market_up_down"]={"up_pct":100*(up-1),"down_pct":100*(down-1)}
    # Retrospective opportunity proxies are report-only and never enter the policy.
    # Require both a verified executable entry proxy and a mature D7 close.
    sig_by_id={s["id"]:s for s in signals}
    for a in active:
        counts=Counter()
        for r in details[a]:
            if r["action"]!="SKIP" or not r["intent"].get("signal_id"):continue
            sid=r["intent"]["signal_id"]; sig=sig_by_id.get(sid)
            if not sig or sig["day"] not in m.days:continue
            reason=r["intent"].get("reason")
            bucket="capacity" if reason=="持股名額已滿" else "other_rejection"
            counts[bucket+"_total"]+=1
            i=m.days.index(sig["day"])+7
            if i>=len(m.days):
                counts[bucket+"_immature"]+=1;continue
            candidates=[q for q in proofs if q.get("signal_id")==sid and q.get("phase")=="D0"
                and q.get("action")=="BUY" and q.get("source_ref") and q.get("limit_locked") is False
                and q.get("halted") is False and q.get("lot_type") in ("ODD","REGULAR")]
            end=m.days[i]
            closes=[b for b in bars if b.get("symbol")==sig["symbol"] and b.get("day")==end
                and b.get("source_ref") and b.get("available_at")
                and ts(b["available_at"])>=at(end,"13:30:00")]
            if not candidates or len(closes)!=1:
                counts[bucket+"_unknown"]+=1;continue
            q=min(candidates,key=lambda x:ts(x["market_at"]))
            try:
                if not ts(sig["received_at"])<ts(q["market_at"])<=ts(q["available_at"]):
                    raise ValueError()
                px=cents(q["price"]); lot=1 if q["lot_type"]=="ODD" else 1000
                qty=affordable(5_000_000,px,lot)
                if qty<=0 or qty>q["executable_shares"]:raise ValueError()
                sale=cents(closes[0]["close"])*qty
                net=sale-fee(sale,"SELL")-px*qty-fee(px*qty,"BUY")
                counts[bucket+("_positive" if net>0 else "_nonpositive")]+=1
            except (ValueError,TypeError,KeyError):
                counts[bucket+"_unknown"]+=1
        result[a]["rejection_opportunity_proxy"]=dict(counts)
    return dict(metrics=result,details=details)

def write_reports(m,res,out):
    out=Path(out)
    (out/"summary.json").write_text(json.dumps(res["metrics"],ensure_ascii=False,indent=2),encoding="utf8")
    for a,items in res["details"].items():
        lines=[f"# {a} 交易日誌","歷史代理研究，未成交及 UNKNOWN 不代表實際交易。"]
        for day in m.days:
            lines.append(f"## {day}")
            for x in items:
                if local_day(x["at"])!=day:continue
                v=x["result"]; i=x["intent"]
                lines.append(f"- {x['symbol']} {x['name']} {x['at']} {x['action']} "
                    f"狀態 {x['status']}，價格 {v.get('price_cents','UNKNOWN')} 分，"
                    f"股數 {v.get('shares','UNKNOWN')}，成本 {v.get('cost_cents','UNKNOWN')} 分。"
                    f"理由 {i.get('reason','UNKNOWN')}。")
            mark=m.db.execute("SELECT payload FROM dot_marks WHERE account=? AND day=?",(a,day)).fetchone()
            if mark:
                v=json.loads(mark[0])
                def currency(x):return "UNKNOWN" if x is None else f"{x/100:,.2f} 元"
                lines.append(f"日終現金 {currency(v['cash_cents'])}，總資產 {currency(v['equity_cents'])}。")
                for pos in v["positions"]:
                    lines.append(f"- 續抱 {pos['symbol']}，{pos['shares']} 股，持有 {pos['age']} 個交易日，"
                        f"成本 {currency(pos['basis_cents'])}，價格 {currency(pos['price_cents'])}。{pos['hold_reason']}。")
        lines.append("## 交易反思\n依已實現結果累積經驗；缺少成交證據或簡報時不推論策略績效。")
        (out/(a+".md")).write_text("\n\n".join(lines)+"\n",encoding="utf8")
    comparisons={}
    for x,y in (("A1","A2"),("B1","B2"),("A1","B1"),("A2","B2")):
        if x not in res["details"] or y not in res["details"]:continue
        def plans(a):
            return {r["intent"].get("signal_id"):dict(action=r["action"],budget=r["intent"].get("budget"),
                reason=r["intent"].get("reason")) for r in res["details"][a] if r["intent"].get("signal_id")}
        left,right=plans(x),plans(y)
        comparisons[x+"-"+y]=[dict(signal_id=k,left=left.get(k),right=right.get(k))
            for k in sorted(set(left)|set(right)) if left.get(k)!=right.get(k)]
    (out/"decision_differences.json").write_text(json.dumps(comparisons,ensure_ascii=False,indent=2),encoding="utf8")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--surface-db",required=True);p.add_argument("--days",nargs="+",required=True)
    p.add_argument("--output",required=True);p.add_argument("--bars",action="append",default=[])
    p.add_argument("--briefs");p.add_argument("--proofs");p.add_argument("--index");p.add_argument("--learning-from");p.add_argument("--resume",action="store_true");p.add_argument("--forward-seal")
    p.add_argument("--slots",type=int,default=5,choices=[3,5,7,10])
    args=p.parse_args()
    out=Path(args.output)
    if out.exists() and not args.resume:raise ValueError("new output directory required")
    if args.resume and not (out/"dot-four.sqlite3").exists():raise ValueError("missing checkpoint")
    signals,candidates=load_surface(args.surface_db)
    bars=[]
    for f in args.bars:
        bars.extend(json.loads(Path(f).read_text(encoding="utf-8-sig")))
    def read(f,default):
        return json.loads(Path(f).read_text(encoding="utf-8-sig")) if f else default
    briefs=read(args.briefs,{})
    proofs=read(args.proofs,[])
    index=read(args.index,[])
    out.mkdir(parents=True,exist_ok=args.resume)
    from seal import code_hash, verify
    seal_id=verify(args.forward_seal,args.days[0],args.learning_from,args.slots) if args.forward_seal else None
    fingerprint=digest(dict(code=code_hash(),seal=seal_id,days=args.days,slots=args.slots,signals=signals,bars=bars,
                            index=index,briefs=briefs,proofs=proofs,policy="close-events-v2"))
    m=FourMarket.resume(out/"dot-four.sqlite3") if args.resume else FourMarket(out/"dot-four.sqlite3",args.days,slots=args.slots)
    try:
        start_after=None
        if args.resume:
            old=m.db.execute("SELECT payload FROM dot_config WHERE id='input_fingerprint'").fetchone()
            if not old or old[0]!=fingerprint or m.days!=args.days:raise ValueError("resume input mismatch")
            start_after=m.db.execute("SELECT MAX(day) FROM dot_marks").fetchone()[0]
            if start_after>=m.days[-1]:raise ValueError("run already complete")
        else:
            m.db.execute("INSERT INTO dot_config VALUES (?,?)",("input_fingerprint",fingerprint))
            if args.learning_from:m.import_learning(args.learning_from)
            m.db.commit()
        res=simulate(m,signals,bars,index,briefs,proofs,start_after=start_after)
        write_reports(m,res,out)
        (out/"candidate_evidence.json").write_text(canon(candidates),encoding="utf8")
        (out/"manifest.json").write_text(canon(dict(days=args.days,signals=len(signals),
            input_sha256=digest(signals),bars_sha256=digest(bars),brief_days=sorted(briefs),
            proof_count=len(proofs),seal_sha256=seal_id,status="FORWARD_CANDIDATE" if seal_id else "EXPLORATORY_NOT_FORWARD",
            calendar="operator supplied observed sessions; completeness requires verification",
            notes="No brief content is reconstructed; no execution proof means no fill.")),encoding="utf8")
        for a in ("A1","A2"):
            m.next_round(a,at(args.days[-1],"23:59:59"))
    finally:m.close()
if __name__=="__main__":main()

