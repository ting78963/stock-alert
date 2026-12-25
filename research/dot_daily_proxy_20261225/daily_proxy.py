"""Offline DOT daily-price proxy. Research ledger only; no broker or network."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
import json

from money_flow_dual_replay_v1 import (ACCOUNTS, PointInTime, digest, local_day,
    require_date, signal_age, ts, verify_commitment)
from money_flow_signal_archive_v1 import canonical

TPE=ZoneInfo("Asia/Taipei")


class Sessions:
    def __init__(self, rows, *, evidence_ref, complete):
        if not evidence_ref or type(complete) is not bool: raise ValueError("calendar evidence required")
        self.rows={}
        previous=None
        for row in rows:
            day=row["day"]; require_date(day)
            op,cl=ts(row["open_at"]),ts(row["close_at"])
            if (previous and day<=previous) or local_day(op).isoformat()!=day or local_day(cl).isoformat()!=day or op>=cl:
                raise ValueError("invalid calendar")
            self.rows[day]=(op,cl);previous=day
        if not self.rows: raise ValueError("empty calendar")
        self.days=list(self.rows)
        self.evidence_ref=evidence_ref
        self.complete=complete

    def next(self,day):
        if not self.complete: return None
        i=self.days.index(day)+1
        return self.days[i] if i<len(self.days) else None


def cents(value):
    try:
        p=Decimal(str(value))*100
        if not p.is_finite() or p<=0 or p!=p.to_integral_value(): raise ValueError("invalid price")
        return int(p)
    except (InvalidOperation,TypeError): raise ValueError("invalid price")


def _price_result(price,market,known,evidence,locked=None,halted=None,**extra):
    if locked not in (None,False,True) or halted not in (None,False,True):
        return dict(status="UNKNOWN")
    if locked is True or halted is True: return dict(status="REJECTED_LOCK_OR_HALT")
    return dict(status="PROXY_ONLY",price_cents=price,market_at=market,available_at=known,
        source_evidence=evidence,lock_status="UNKNOWN" if locked is None else "UNLOCKED",
        halt_status="UNKNOWN" if halted is None else "NOT_HALTED",**extra)


def d0_print(decision, trades, *, sessions, as_of, audit_unverified=False):
    day=local_day(decision["at"]).isoformat()
    if day not in sessions.rows: return dict(status="UNKNOWN")
    op,cl=sessions.rows[day]; at=ts(decision["at"]); end=ts(as_of)
    if not op<=at<cl or end<at: return dict(status="UNKNOWN")
    candidates=[]
    for row in trades:
        if row.get("kind")!="trade" or row.get("symbol")!=decision["symbol"] or row.get("revision")!=0:
            continue
        if not row.get("source_evidence") or row.get("origin")=="BACKFILL": continue
        live_proven=row.get("origin")=="LIVE" and bool(row.get("origin_evidence"))
        if not live_proven and not audit_unverified: continue
        try:
            market,known=ts(row["event_time"]),ts(row["available_at"])
            price=cents(row["price"])
            qty=row["shares"]
            if type(qty) is not int or qty<=0: continue
            if not (at<market<=known<=end and op<=market<cl and known<=cl): continue
        except (KeyError,ValueError,TypeError): continue
        candidates.append((known,market,str(row["id"]),price,qty,row))
    if not candidates: return dict(status="PENDING" if end<cl else "UNKNOWN")
    known,market,ident,price,qty,row=min(candidates,key=lambda x:x[:3])
    if qty<decision["shares"]: return dict(status="REJECTED_PRINT_SIZE",available_at=known)
    if row.get("origin")!="LIVE" or not row.get("origin_evidence"):
        return dict(status="HISTORICAL_PROXY_ONLY",market_at=market,available_at=known,
                    price_cents=price,origin="UNKNOWN",observation_id=ident)
    return _price_result(price,market,known,row["source_evidence"],row.get("locked"),row.get("halted"),
        model="d0_observed_print_proxy",observation_id=ident,origin=row.get("origin","UNKNOWN"),
        liquidity="UNKNOWN")


def daily_price(decision, bars, *, sessions, as_of):
    """PRE_CLOSE commits before close; POST_CLOSE uses the next session open."""
    at=ts(decision["at"]); end=ts(as_of); day=local_day(at).isoformat()
    if not sessions.complete or day not in sessions.rows or end<at: return dict(status="UNKNOWN")
    op,cl=sessions.rows[day]; mode=decision["mode"]
    if mode=="PRE_CLOSE":
        if not op<=at<cl: return dict(status="REJECTED_TIMING")
        target=day; field="close"; market=cl
    elif mode=="POST_CLOSE":
        if at<cl: return dict(status="REJECTED_TIMING")
        target=sessions.next(day)
        if target is None: return dict(status="UNKNOWN")
        field="open";market=sessions.rows[target][0]
    else: return dict(status="UNKNOWN")
    if end<market: return dict(status="PENDING")
    candidates=[b for b in bars if b.get("symbol")==decision["symbol"] and b.get("day")==target]
    if len(candidates)!=1: return dict(status="UNKNOWN")
    b=candidates[0]
    if not b.get("source_evidence"): return dict(status="UNKNOWN")
    try:
        known=ts(b[field+"_available_at"])
        if known<market: return dict(status="UNKNOWN")
        if field=="close" and b.get("complete") is not True: return dict(status="UNKNOWN")
        if known>end: return dict(status="PENDING")
        price=b[field+"_cents"]
        if type(price) is not int or price<=0: return dict(status="UNKNOWN")
    except (KeyError,ValueError,TypeError): return dict(status="UNKNOWN")
    # Only status evidence for this price instant may affect the proxy.
    status=b.get(field+"_market_status") or {}
    if not status.get("source_evidence") or status.get("market_at")!=market:
        status={}
    return _price_result(price,market,known,b["source_evidence"],status.get("locked"),status.get("halted"),
        model="daily_"+field+"_proxy",liquidity="UNKNOWN",calendar_ref=sessions.evidence_ref)


def execute(accounts, *, account, seal, engine_sha256, expected_sha256, decision,
            evidence_rows, trades, bars, sessions, as_of, final=False):
    """Atomic research ledger adapter. Decisions and results remain immutable.
    Call with final=True only when the execution window is independently closed.
    """
    body=verify_commitment(seal,engine_sha256=engine_sha256,expected_sha256=expected_sha256)
    if not sessions.complete: raise ValueError("verified complete calendar required")
    if account not in ACCOUNTS: raise ValueError("invalid account")
    d=decision; at=ts(d["at"]); end=ts(as_of); day=local_day(at).isoformat()
    if day!=body["trade_day"] or at<=body["locked_at"] or end<at: raise ValueError("invalid session")
    if d["action"] not in ("BUY","SELL","SKIP") or type(d["shares"]) is not int or (
        d["shares"]!=0 if d["action"]=="SKIP" else d["shares"]<=0):
        raise ValueError("invalid action")
    if d["strategy_hash"]!=digest(body["accounts"][account]["strategy"]): raise ValueError("strategy mismatch")
    visible=PointInTime(evidence_rows).before(at)
    refs=d["entry_refs"]; by_id={r["id"]:r for r in visible}
    if not refs or not set(refs)<=set(by_id) or d["signal_id"] not in refs:
        raise ValueError("missing causal evidence")
    signal=by_id[d["signal_id"]]
    if signal.get("kind")!="signal" or signal.get("symbol")!=d["symbol"]: raise ValueError("invalid signal")
    age=signal_age(signal["trade_day"],day,sessions.days)
    if (age==0)!=(d["mode"]=="D0_PRINT"): raise ValueError("invalid D0/D1 mode")
    for ref in refs:
        r=by_id[ref]
        if r.get("kind") in ("daily_bar","daily_ohlc") and local_day(r["event_time"]).isoformat()==day:
            if d["mode"]!="POST_CLOSE" or r.get("complete") is not True:
                raise ValueError("same-day final bar unavailable to pre-close decision")
    if d["mode"]=="POST_CLOSE" and not any(by_id[r].get("kind") in ("daily_bar","daily_ohlc")
        and by_id[r].get("symbol")==d["symbol"] and by_id[r].get("complete") is True
        and local_day(by_id[r]["event_time"]).isoformat()==day and day in sessions.rows
        and ts(by_id[r]["event_time"])==sessions.rows[day][1] for r in refs):
        raise ValueError("post-close decision requires released complete bar")
    policy=body["common_rules"]["cost_policy"]
    if set(policy)!={"version","buy_bps","sell_bps","minimum_cents"} or not policy["version"] or any(
        type(policy[k]) is not int or policy[k]<0 for k in ("buy_bps","sell_bps","minimum_cents")):
        raise ValueError("invalid sealed cost policy")
    ident=d["id"]
    if not isinstance(ident,str) or not ident: raise ValueError("decision id required")
    intent=canonical(dict(decision=d,seal=expected_sha256,account=account))
    evidence=canonical(dict(refs=refs,rows=[by_id[r] for r in refs]))
    db=accounts._db; db.execute("BEGIN IMMEDIATE")
    try:
        old=db.execute("SELECT intent,evidence FROM paper_decisions WHERE account=? AND id=?",(account,ident)).fetchone()
        if old and (old[0]!=intent or old[1]!=evidence): raise ValueError("immutable decision conflict")
        prior=db.execute("SELECT status,detail FROM paper_results WHERE account=? AND id=?",(account,ident)).fetchone()
        if prior:
            db.commit();return dict(status=prior[0],**json.loads(prior[1]))
        if not old:
            accounts._accounts[account]._chronology(at)
            pending=db.execute("""SELECT 1 FROM paper_decisions d WHERE account=? AND action!='SKIP'
                AND NOT EXISTS (SELECT 1 FROM paper_results r WHERE r.account=d.account AND r.id=d.id) LIMIT 1""",
                (account,)).fetchone()
            if pending: raise ValueError("resolve previous decision first")
            db.execute("INSERT OR IGNORE INTO signal_anchors VALUES (?,?,?)",
                (account,d["signal_id"],signal["trade_day"]))
            anchor=db.execute("SELECT signal_day FROM signal_anchors WHERE account=? AND signal_id=?",
                (account,d["signal_id"])).fetchone()[0]
            if anchor!=signal["trade_day"]: raise ValueError("signal anchor conflict")
            db.execute("INSERT INTO paper_decisions VALUES (?,?,?,?,?,?,?,?)",
                (account,ident,at,d["symbol"],d["action"],d["shares"],intent,evidence))
        if d["action"]=="SKIP":
            result=dict(symbol=d["symbol"],model="no_order",cost_model_version=policy["version"])
            db.execute("INSERT INTO paper_results VALUES (?,?,?,?,?)",(account,ident,at,"NO_TRADE",canonical(result)))
            db.commit();return dict(status="NO_TRADE",**result)
        px=d0_print(d,trades,sessions=sessions,as_of=end) if d["mode"]=="D0_PRINT" else daily_price(d,bars,sessions=sessions,as_of=end)
        if px["status"] in ("PENDING","UNKNOWN","HISTORICAL_PROXY_ONLY") and final:
            target=sessions.next(day) if d["mode"]=="POST_CLOSE" else day
            if not target or target not in sessions.rows or end<sessions.rows[target][1]:
                raise ValueError("execution window not closed")
        if px["status"] in ("PENDING","UNKNOWN","HISTORICAL_PROXY_ONLY") and not final:
            db.commit();return dict(status="PENDING",reason=px["status"])
        result=dict(px);status=result.pop("status")
        result.update(symbol=d["symbol"],cost_model_version=policy["version"],proxy_status=status)
        when=end
        if status=="PROXY_ONLY":
            price=px["price_cents"];qty=d["shares"];amount=price*qty;buy=d["action"]=="BUY"
            cost=max(policy["minimum_cents"],(amount*policy["buy_bps" if buy else "sell_bps"]+9999)//10000)
            cash=(-amount if buy else amount)-cost; change=qty if buy else -qty
            state=accounts.state(account)
            status=("REJECTED_CAPITAL" if state["cash_cents"]+cash<0 else
                    "REJECTED_POSITION" if state["positions"].get(d["symbol"],0)+change<0 else "SIMULATED_FILL")
            result.update(shares=qty,cost_cents=cost)
            if status=="SIMULATED_FILL": result.update(cash_delta_cents=cash,share_delta=change)
            when=px["available_at"]
        elif status in ("PENDING","UNKNOWN","HISTORICAL_PROXY_ONLY"): status="UNKNOWN_OR_UNFILLED"
        accounts._accounts[account]._chronology(when)
        db.execute("INSERT INTO paper_results VALUES (?,?,?,?,?)",(account,ident,when,status,canonical(result)))
        db.commit();return dict(status=status,**result)
    except BaseException:
        db.rollback();raise

