"""Hamilton close-confirmed event policy. All discretionary proxies are exploratory."""
import json
from engine import FourMarket, CAPITAL, COST, at, cents, canon, ts, fee

POLICY = {"version":"hamilton-close-events-v2",
    "individual":"10MA exit > market defense > 5MA crossing",
    "market":"5MA/20MA crossing; weakest close/MA10 first",
    "market_reduction":"price distance below crossed MA / MA, applied to weakest 1 or 2",
    "status":"EXPLORATORY_PROXY_NOT_APPROVED"}

class CloseMarket(FourMarket):
    def plan_entry(self,a,signal,t,rows,brief=None):
        eligible=super().plan_entry(a,signal,t,rows,brief)
        if a.endswith("2"):
            ident=a+":"+signal["id"]
            row=self.db.execute("SELECT intent FROM paper_decisions WHERE account=? AND id=?",(a,ident)).fetchone()
            intent=json.loads(row[0])
            clean=a.startswith("B") or (self.versions[a]==1 and self.learn[a]["closed"]==0)
            self.journal(a,t,"decision_contrast",dict(signal_id=signal["id"],
                snapshot_sha256=__import__("hashlib").sha256(canon(self.state(a)).encode()).hexdigest(),
                status="CLEAN_POLICY_SNAPSHOT" if clean and brief else "UNKNOWN",
                baseline={"action":intent["baseline_action"],"reason":intent["baseline_reason"],
                          "budget":intent["baseline_budget"]} if clean and brief else None,
                adjusted={"action":"BUY" if eligible else "SKIP","reason":intent["reason"],
                          "budget":intent["budget"]} if clean and brief else None,
                brief=brief if clean else None))
        return eligible

    def last_edge(self,a,key):
        for row in self.db.execute("SELECT payload FROM dot_journal WHERE account=? AND kind='ma_event_state' ORDER BY seq DESC",(a,)):
            v=json.loads(row[0])
            if v["key"]==key:return v
        return {}

    def edge(self,a,key,day,t,previous,current):
        old=self.last_edge(a,key)
        if old.get("day")==day:return False
        active=old.get("active",False)
        fired=False
        if current>0:
            active=False
        elif current<0:
            fired=not active and previous>0
            active=True
        payload=dict(key=key,day=day,active=active,fired=fired)
        self.journal(a,t,"ma_event_state",payload)
        return fired

    def cycle_pnl(self,a,sym,close):
        m=self.meta[a][sym]
        gross=m["shares"]*close
        return m.get("realized",0)+gross-fee(gross,"SELL")-m["basis"]

    def execute(self,a,sym,t,proof):
        p=self.pending[a].get(sym)
        if not p:return "NO_PENDING"
        if p.get("mode")=="OPEN":
            valid=False
            try:
                valid=bool(proof and proof.get("source_ref") and proof.get("symbol")==sym
                    and proof.get("action")==p["action"] and proof.get("limit_locked") is False
                    and proof.get("halted") is False and proof.get("lot_type") in ("ODD","REGULAR","PROXY_INTEGER")
                    and (proof.get("lot_type")=="PROXY_INTEGER" or
                         (type(proof.get("executable_shares")) is int and proof["executable_shares"]>0))
                    and p["decision_at"]<ts(proof["market_at"])<=ts(proof["available_at"])<=t)
                if valid and proof["lot_type"]=="PROXY_INTEGER":
                    from execution_evidence_v1 import execution_evidence, PROXY_MODEL
                    valid=proof.get("proxy_model")==PROXY_MODEL
                    if valid: execution_evidence(proof,ts(proof["available_at"]),t)
                elif valid and p["action"]=="SELL":
                    lot=1 if proof["lot_type"]=="ODD" else 1000
                    valid=p["qty"]%lot==0 and p["qty"]<=proof["executable_shares"]
                if valid:cents(proof["price"])
            except (ValueError,KeyError,TypeError):valid=False
            if not valid:
                self.journal(a,t,"execution_attempt",dict(id=p["id"],symbol=sym,
                    status="PENDING",reason="成交證據不足或停牌／鎖價",proof=proof))
                p["retry"]=True
                return "PENDING"
        status=super().execute(a,sym,t,proof)
        if status=="SIMULATED_FILL" and p["action"]=="SELL" and sym in self.meta[a]:
            # The base ledger has already updated remaining basis. Recover this
            # sale's realized amount from the latest immutable learning entry.
            row=self.db.execute("SELECT payload FROM dot_journal WHERE account=? AND kind='learning' ORDER BY seq DESC LIMIT 1",(a,)).fetchone()
            if row:
                m=self.meta[a][sym]
                m["realized"]=m.get("realized",0)+json.loads(row[0])["realized_cents"]
        if status!="SIMULATED_FILL" and p.get("mode")=="D0_ROTATION":
            self.pending[a].pop(sym,None)
        return status

    def rotation_review(self,a,signal,t,bars,brief=None):
        if not a.startswith("B") or (a.endswith("2") and brief is None):
            return None
        from engine import known_bars,features
        state=self.state(a);sym=signal["symbol"]
        if len(state["positions"])<5 or sym in state["positions"]:return None
        rows=known_bars(bars,sym,signal["day"],t)
        f=features(rows,signal.get("price_cents"))
        if f["status"]!="PASS" or len(f.get("overhead",[]))<2:return None
        px=signal["price_cents"];risk=px-f["ma"][10]
        if not 0<risk<=px*.05 or any(0<m-px<=px*.03 for m in f["overhead"]):return None
        weak=[]
        for held,qty in state["positions"].items():
            if held in self.pending[a]:continue
            h=known_bars(bars,held,signal["day"],t)
            if len(h)<20:continue
            c=[cents(x["close"]) for x in h];m5=sum(c[-5:])/5;m10=sum(c[-10:])/10
            if m10<=c[-1]<m5:
                weak.append((c[-1]/m10,held,qty))
        if not weak:return None
        strength,held,qty=min(weak)
        ident=f"{a}:rotation_sell:{signal['id']}"
        reason="新訊號均線及風險通過，原持股收盤低於5MA且守10MA，探索汰弱留強"
        self.record(a,ident,t,held,"SELL",qty,reason,dict(mode="D0_ROTATION",
            signal_id=signal["id"],new_symbol=sym,held_strength=strength,features=f))
        self.pending[a][held]=dict(id=ident,action="SELL",qty=qty,day=signal["day"],
            decision_at=t,mode="D0_ROTATION",signal_id=signal["id"],rotation_signal=signal,
            rotation_brief=brief if a.endswith("2") else None)
        self.journal(a,t,"rotation_review",dict(old_symbol=held,new_symbol=sym,signal_id=signal["id"],
            reason=reason,original_cycle_day=self.meta[a][held]["day"],counterfactual="hold until original D7"))
        return held

    def rotation_buy(self,a,signal,brief,t):
        sym=signal["symbol"];state=self.state(a)
        if len(state["positions"])>=5 or sym in state["positions"] or sym in self.pending[a]:return False
        budget=min(5_000_000,state["cash_cents"])
        if a.endswith("2"):
            if brief is None:return False
            budget=min(budget,max(0,int(CAPITAL*brief["target_pct"]/100)-sum(x["spent"] for x in self.meta[a].values())))
        if budget<=COST["minimum_cents"]:return False
        ident=f"{a}:rotation_buy:{signal['id']}"
        self.record(a,ident,t,sym,"BUY",0,"原持股已成交釋放名額，依新訊號計畫進場",
            dict(signal_id=signal["id"],budget=budget,brief=brief,mode="D0_ROTATION"))
        self.pending[a][sym]=dict(id=ident,action="BUY",budget=budget,day=signal["day"],
            decision_at=t,signal_id=signal["id"],mode="D0_ROTATION")
        return True

    def queue_close(self,a,day,t,sym,action,qty,budget,reason,proof):
        if sym in self.pending[a]:return
        ident=f"{a}:close:{day}:{sym}"
        self.record(a,ident,t,sym,action,qty,reason,{"mode":"NEXT_OPEN",
            "policy":POLICY,"data":proof,"budget":budget})
        self.pending[a][sym]=dict(id=ident,action=action,qty=qty,budget=budget,day=day,
            decision_at=t,reason=reason,mode="OPEN",retry=True)

    def post_close(self,a,day,t,histories,index_rows=(),brief=None):
        if not a.endswith("2"):brief=None
        # Once per account and close, even if the process is called twice.
        marker=self.db.execute("SELECT 1 FROM dot_journal WHERE account=? AND kind='close_done' AND at=?",
                               (a,t)).fetchone()
        if marker:return
        from engine import known_bars
        idx=sorted((r for r in index_rows if r.get("source_ref") and r.get("available_at")
            and r.get("day",day)<=day and at(r["day"],"13:30:00")<=ts(r["available_at"])<=t),
            key=lambda r:r["day"])
        market_events={}
        market_below={}
        if len(idx)>=6 and idx[-1]["day"]==day:
            c=[cents(r["close"]) for r in idx]
            for n in (5,20):
                if len(c)<n+1:continue
                prev=c[-2]-sum(c[-n-1:-1])/n; now=c[-1]-sum(c[-n:])/n
                market_events[n]=self.edge(a,"INDEX:"+str(n),day,t,prev,now)
                market_below[n]=now<0
        state=self.state(a)
        entries=[]
        for sym,qty in state["positions"].items():
            rows=known_bars(histories,sym,"9999-12-31",t)
            if len(rows)<11 or rows[-1]["day"]!=day:continue
            c=[cents(r["close"]) for r in rows]
            ma5=sum(c[-5:])/5; ma10=sum(c[-10:])/10
            prev5=c[-2]-sum(c[-6:-1])/5; now5=c[-1]-ma5
            cross5=self.edge(a,"STOCK:"+sym+":"+self.meta[a][sym]["day"],day,t,prev5,now5)
            pnl=self.cycle_pnl(a,sym,c[-1])
            entries.append(dict(sym=sym,qty=qty,close=c[-1],ma5=ma5,ma10=ma10,
                cross5=cross5,pnl=pnl,strength=c[-1]/ma10,rows=rows))
        ranked=sorted(entries,key=lambda e:(e["strength"],e["sym"]))
        market_level=20 if market_events.get(20) else 5 if market_events.get(5) else None
        selected={e["sym"] for e in ranked[:2 if market_level==20 else 1]} if market_level else set()
        for e in ranked:
            sym=e["sym"]; qty=e["qty"]; m=self.meta[a][sym]
            if sym in self.pending[a]:continue
            action=None; n=0; budget=0; reason=""
            if a.startswith("B") and e["close"]<e["ma10"]:
                action,n,reason="SELL",qty,"完整收盤跌破10MA，下一開盤全部出場"
            elif a.startswith("B") and market_level and sym in selected:
                last=sorted(idx,key=lambda r:r["day"])
                c=[cents(r["close"]) for r in last]
                avg=sum(c[-market_level:])/market_level
                distance=max(0,(avg-c[-1])/avg)
                n=max(1,min(qty,round(qty*distance)))
                action,reason="SELL",f"大盤跌破{market_level}MA，依偏離幅度優先降低較弱部位"
            elif a.startswith("B") and e["cross5"]:
                if e["pnl"]>0:
                    action,n,reason="SELL",max(1,qty//2),"整輪獲利且首次跌破5MA，減碼剩餘一半"
                elif e["pnl"]<0 and e["close"]>=e["ma10"] and market_below and not any(market_below.values()):
                    budget=min(10_000_000-m["spent"],state["cash_cents"])
                    if a.endswith("2"):
                        if brief is None:budget=0
                        else:budget=min(budget,max(0,int(CAPITAL*brief["target_pct"]/100)-sum(x["spent"] for x in self.meta[a].values())))
                    if budget>COST["minimum_cents"]:
                        action,reason="BUY","整輪虧損且跌破5MA、守住10MA，評估健康回檔加碼"
                # neutral or blocked events remain consumed until a close above 5MA
            elif not a.startswith("B") and len(e["rows"])>=20:
                c=[cents(r["close"]) for r in e["rows"]]
                if e["close"]<sum(c[-20:])/20:
                    action,n,reason="SELL",qty,"自主探索：完整收盤跌破20MA"
            baseline={"action":action or "HOLD","quantity":n,"budget":budget,"reason":reason}
            if a.endswith("2") and brief and not market_level and action!="SELL" and ranked and sym==ranked[0]["sym"]:
                exposure=sum(x["spent"] for x in self.meta[a].values())
                if exposure>CAPITAL*brief["target_pct"]/100:
                    action,n,budget,reason="SELL",max(1,qty//2),0,"簡報曝險目標低於目前投入，探索減碼"
            if a.endswith("2"):
                clean=a.startswith("B") or (self.versions[a]==1 and self.learn[a]["closed"]==0)
                self.journal(a,t,"decision_contrast",dict(symbol=sym,
                    snapshot_sha256=__import__("hashlib").sha256(canon([state,e["close"],e["ma5"],e["ma10"]]).encode()).hexdigest(),
                    status="CLEAN_POLICY_SNAPSHOT" if clean and brief else "UNKNOWN",
                    baseline=baseline if clean and brief else None,
                    adjusted={"action":action or "HOLD","quantity":n,"budget":budget} if clean and brief else None,
                    brief=brief if clean else None))
            if action:
                detail=dict(cycle_net_cents=e["pnl"],close=e["close"],ma5=e["ma5"],ma10=e["ma10"],
                    cross5=e["cross5"],market_level=market_level,remaining_budget=10_000_000-m["spent"],
                    source_ref=e["rows"][-1]["source_ref"],available_at=e["rows"][-1]["available_at"])
                self.queue_close(a,day,t,sym,action,n,budget,reason,detail)
        self.journal(a,t,"close_done",dict(day=day,policy=POLICY["version"]))

    @classmethod
    def resume(cls,path):
        import sqlite3
        from types import SimpleNamespace
        from engine import PaperLedger, ACCOUNTS
        obj=cls.__new__(cls)
        obj.db=sqlite3.connect(path);obj.db.row_factory=sqlite3.Row
        config=json.loads(obj.db.execute("SELECT payload FROM dot_config WHERE id='calendar'").fetchone()[0])
        obj.days=config["days"];obj.slots=config["slots"]
        obj.ledgers={a:PaperLedger(SimpleNamespace(db=obj.db),None,account=a,
            capital_cents=CAPITAL,mode="offline_replay") for a in ACCOUNTS}
        obj.meta={};obj.pending={};obj.learn={};obj.versions={}
        for a in ACCOUNTS:
            row=obj.db.execute("SELECT payload FROM dot_journal WHERE account=? AND kind='runtime_checkpoint' ORDER BY seq DESC LIMIT 1",(a,)).fetchone()
            if not row:raise ValueError("no completed session checkpoint")
            v=json.loads(row[0])
            obj.meta[a]=v["meta"];obj.pending[a]=v["pending"]
            obj.learn[a]=v["learn"];obj.versions[a]=v["version"]
        return obj

    def checkpoint(self,day,t):
        for a in self.ledgers:
            self.journal(a,t,"runtime_checkpoint",dict(day=day,meta=self.meta[a],
                pending=self.pending[a],learn=self.learn[a],version=self.versions[a]))
        self.db.commit()

