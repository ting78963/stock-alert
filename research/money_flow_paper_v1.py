"""Research-only paper ledger. No broker, order endpoint, or predictive strategy.
All prices/cash/costs use integer TWD cents; caller explicitly configures capital.
"""
from datetime import datetime, timezone
from decimal import Decimal
import json
from money_flow_signal_archive_v1 import stamp, canonical, TPE
from money_flow_v1 import compact

def _positive_int(value, allow_zero=False):
    if type(value) is not int or value < (0 if allow_zero else 1):
        raise ValueError("invalid integer amount")
    return value

def ensure_paper_schema(db):
    """Initialize the ledger without opening a hypothetical account."""
    db.executescript("""
          CREATE TABLE IF NOT EXISTS paper_accounts (
            account TEXT PRIMARY KEY, capital_cents INTEGER NOT NULL, mode TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS paper_decisions (
            account TEXT NOT NULL, id TEXT NOT NULL, at TEXT NOT NULL,
            symbol TEXT NOT NULL, action TEXT NOT NULL, shares INTEGER NOT NULL,
            intent TEXT NOT NULL, evidence TEXT NOT NULL, PRIMARY KEY(account,id));
          CREATE TABLE IF NOT EXISTS paper_results (
            account TEXT NOT NULL, id TEXT NOT NULL, at TEXT NOT NULL,
            status TEXT NOT NULL, detail TEXT NOT NULL, PRIMARY KEY(account,id));
        """)


class PaperLedger:
    def __init__(self, archive, market, *, account, capital_cents, mode):
        if not account or mode not in {"live_paper","offline_replay"}:
            raise ValueError("account and explicit simulation mode required")
        _positive_int(capital_cents)
        self.db=archive.db
        self.market=market
        self.account=account
        self.mode=mode
        ensure_paper_schema(self.db)
        self.db.execute("INSERT OR IGNORE INTO paper_accounts VALUES (?,?,?)",(account,capital_cents,mode))
        row=self.db.execute("SELECT capital_cents,mode FROM paper_accounts WHERE account=?",(account,)).fetchone()
        if tuple(row)!=(capital_cents,mode):
            raise ValueError("immutable account configuration")

    def _now(self, as_of):
        if self.mode=="live_paper":
            if as_of is not None:
                raise ValueError("live paper uses actual current time")
            return stamp(datetime.now(timezone.utc))
        if as_of is None:
            raise ValueError("replay explicitly requires cutoff")
        return stamp(as_of)

    def _chronology(self, now):
        latest=self.db.execute("""
            SELECT MAX(at) FROM (
              SELECT at FROM paper_decisions WHERE account=?
              UNION ALL SELECT at FROM paper_results WHERE account=?)""",
              (self.account,self.account)).fetchone()[0]
        if latest and now<latest:
            raise ValueError("cannot backdate ledger")

    def decide(self, *, decision_id, signal_id, symbol, action, shares, reason,
               strategy_version, minutes, as_of=None, round_id=None):
        if not all(isinstance(x,str) and x.strip() for x in
                   (decision_id,signal_id,symbol,reason,strategy_version)):
            raise ValueError("missing decision identity or reason")
        if action not in {"BUY","SELL","SKIP"}:
            raise ValueError("invalid paper action")
        _positive_int(shares,allow_zero=action=="SKIP")
        if action=="SKIP" and shares!=0:
            raise ValueError("skip cannot order shares")
        if not 1<=len(minutes)<=30:
            raise ValueError("explicit 1-30 minute evidence window required")
        minute_keys=sorted(stamp(m) for m in minutes)
        if len(set(minute_keys))!=len(minute_keys):
            raise ValueError("duplicate minute")
        base_intent=dict(signal_id=signal_id,symbol=symbol,action=action,
                         shares=shares,reason=reason,strategy_version=strategy_version,minutes=minute_keys)
        if round_id is not None:base_intent["round_id"]=round_id
        intent=canonical(base_intent)
        now=self._now(as_of)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            old=self.db.execute("SELECT intent FROM paper_decisions WHERE account=? AND id=?",
                                (self.account,decision_id)).fetchone()
            if old:
                if old[0]!=intent:raise ValueError("immutable decision conflict")
                self.db.commit();return False
            self._chronology(now)
            evidence_cutoff=now
            if round_id is not None:
                from money_flow_dot_round_v1 import verify_paper_choice
                evidence_cutoff=verify_paper_choice(self.db,round_id=round_id,account=self.account,mode=self.mode,now=now,signal_id=signal_id,symbol=symbol,action=action,shares=shares,reason=reason,strategy_version=strategy_version,minute_keys=minute_keys)
            signal=self.db.execute("SELECT * FROM events WHERE event_id=? AND kind='signal' AND symbol=? AND signal_at<=? AND received_at<=?",
                                   (signal_id,symbol,evidence_cutoff,evidence_cutoff)).fetchone()
            if not signal:
                raise ValueError("signal not available at cutoff")
            if action!="SKIP":
                pending=self.db.execute("""SELECT 1 FROM paper_decisions d
                    WHERE account=? AND action!='SKIP' AND NOT EXISTS
                    (SELECT 1 FROM paper_results r WHERE r.account=d.account AND r.id=d.id) LIMIT 1""",(self.account,)).fetchone()
                if pending:raise ValueError("resolve previous paper action first")
            cutoff=datetime.fromisoformat(evidence_cutoff)
            evidence=[]
            for m in minute_keys:
                minute=datetime.fromisoformat(m)
                if minute.astimezone(TPE).date()!=cutoff.astimezone(TPE).date():
                    raise ValueError("minute must be in decision session")
                result=self.market.snapshot(symbol,minute,cutoff)
                if action!="SKIP" and result["status"]!="complete":
                    raise ValueError("incomplete money-flow evidence")
                proof=result.get("coverage")
                evidence.append({"minute":m,"snapshot":json.loads(compact(result)),
                    "coverage":None if proof is None else {"observed_at":stamp(proof.observed_at),
                       "source":proof.source,"expected_count":proof.expected_count,"expected_shares":proof.expected_shares}})
            payload=canonical(dict(signal_id=signal_id,signal_digest=signal["digest"],
                                   cutoff=evidence_cutoff,minutes=evidence))
            self.db.execute("INSERT INTO paper_decisions VALUES (?,?,?,?,?,?,?,?)",
                            (self.account,decision_id,now,symbol,action,shares,intent,payload))
            if round_id is not None:
                self.db.execute("INSERT INTO dot_paper_links VALUES (?,?,?,?)",(self.account,round_id,symbol,decision_id))
            self.db.commit();return True
        except BaseException:
            self.db.rollback();raise

    def account_state(self):
        cash=self.db.execute("SELECT capital_cents FROM paper_accounts WHERE account=?",(self.account,)).fetchone()[0]
        positions={}
        for row in self.db.execute("SELECT detail FROM paper_results WHERE account=? AND status='SIMULATED_FILL' ORDER BY at,id",(self.account,)):
            r=json.loads(row[0]);cash+=r["cash_delta_cents"]
            positions[r["symbol"]]=positions.get(r["symbol"],0)+r["share_delta"]
        return {"cash_cents":cash,"positions":{k:v for k,v in positions.items() if v}}


    def performance(self):
        """Realized FIFO P&L in cents, including recorded costs. No future marks."""
        from fractions import Fraction
        from collections import deque
        lots={}
        realized=Fraction(0)
        fills=0
        for row in self.db.execute("""SELECT d.symbol,d.action,r.detail FROM paper_results r
            JOIN paper_decisions d ON d.account=r.account AND d.id=r.id
            WHERE r.account=? AND r.status='SIMULATED_FILL' ORDER BY r.at,r.id""",(self.account,)):
            symbol,action,raw=row
            d=json.loads(raw)
            qty=d["shares"]
            cost=d["cost_cents"]
            price=d["price_cents"]
            queue=lots.setdefault(symbol,deque())
            if action=="BUY":
                queue.append([qty,Fraction(price*qty+cost,qty)])
            else:
                if sum(x[0] for x in queue)<qty:
                    raise ValueError("inconsistent paper position")
                basis=Fraction(0)
                remaining=qty
                while remaining:
                    lot=queue[0]
                    n=min(remaining,lot[0])
                    basis+=n*lot[1]
                    lot[0]-=n
                    remaining-=n
                    if not lot[0]:queue.popleft()
                realized+=price*qty-cost-basis
            fills+=1
        return {"realized_net_cents":round(realized),"simulated_fills":fills,
                "open_shares":{s:sum(x[0] for x in q) for s,q in lots.items() if q},
                "unrealized_pnl":None}

    def simulate(self, decision_id, *, cost_cents, cost_model_version, as_of=None):
        """Earliest observed original trade after decision, never the signal price.
        Conservative one-print liquidity/cash constraints; not actual fill proof.
        No result is produced without an eligible trade until session expires.
        """
        _positive_int(cost_cents,allow_zero=True)
        if not isinstance(cost_model_version,str) or not cost_model_version.strip():
            raise ValueError("explicit cost assumption required")
        now=self._now(as_of)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            d=self.db.execute("SELECT * FROM paper_decisions WHERE account=? AND id=?",(self.account,decision_id)).fetchone()
            if not d or d["action"]=="SKIP":raise ValueError("no actionable paper decision")
            prior=self.db.execute("SELECT status,detail FROM paper_results WHERE account=? AND id=?",(self.account,decision_id)).fetchone()
            if prior:
                self.db.commit();return {"status":prior[0],**json.loads(prior[1])}
            self._chronology(now)
            day=datetime.fromisoformat(d["at"]).astimezone(TPE).date().isoformat()
            detail={"symbol":d["symbol"],"model":"first-observed-trade-v1","cost_model_version":cost_model_version}
            status="EXPIRED"
            if day==datetime.fromisoformat(now).astimezone(TPE).date().isoformat():
                row=self.market.db.execute("""SELECT serial,revision,traded,observed,price,shares FROM observations
                    WHERE symbol=? AND day=? AND revision=0 AND traded>? AND observed>? AND observed<=?
                    ORDER BY observed,traded,serial LIMIT 1""",(d["symbol"],day,d["at"],d["at"],now)).fetchone()
                if not row:
                    self.db.commit();return {"status":"PENDING"}
                serial,revision,traded,observed,price,available=row
                cents=Decimal(price)*100
                if cents!=cents.to_integral_value() or cents<=0:raise ValueError("price cannot be represented in cents")
                price_cents=int(cents);amount=price_cents*d["shares"]
                buying=d["action"]=="BUY"
                cash_delta=(-amount if buying else amount)-cost_cents
                share_delta=d["shares"] if buying else -d["shares"]
                state=self.account_state()
                detail.update(serial=serial,revision=revision,traded_at=traded,observed_at=observed,
                              price_cents=price_cents,shares=d["shares"],cost_cents=cost_cents)
                status="REJECTED_LIQUIDITY" if available<d["shares"] else (
                    "REJECTED_CAPITAL" if state["cash_cents"]+cash_delta<0 else (
                    "REJECTED_POSITION" if state["positions"].get(d["symbol"],0)+share_delta<0 else "SIMULATED_FILL"))
                if status=="SIMULATED_FILL":
                    detail.update(cash_delta_cents=cash_delta,share_delta=share_delta)
            self.db.execute("INSERT INTO paper_results VALUES (?,?,?,?,?)",(self.account,decision_id,now,status,canonical(detail)))
            self.db.commit();return {"status":status,**detail}
        except BaseException:
            self.db.rollback();raise

