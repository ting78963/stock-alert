"""Two-way industry discovery. Research only; no trading candidate or order API."""
from datetime import datetime, timedelta
from engine import at, ts, digest
from governance_v1 import require
from industry_research_v1 import HORIZONS, OWNERS

EVENT_TYPES = ("MARKET_REPORT","SUBSTANTIVE","REHASH","UNKNOWN")
TOPICS = ("DEMAND","TECHNOLOGY","POLICY","ORDERS","REVENUE","SUPPLY_CHAIN","OTHER")
MILESTONES = ("FIRST_VERIFIED_NEWS","HEAT_ANOMALY","PRICE_VOLUME_STRENGTH","FIRST_RECOGNITION")


def heat(days, records, coverage, sources, scope, *, asof):
    """33 consecutive calendar days, oldest first. Explicit source coverage required."""
    require(len(days)==33 and len(set(days))==33 and all(
        datetime.fromisoformat(b)-datetime.fromisoformat(a)==timedelta(days=1)
        for a,b in zip(days,days[1:])), "33 calendar days required")
    unknown=dict(ratio=None,status="UNKNOWN",scope=scope or "UNKNOWN")
    require(ts(asof)>=at(days[-1],"23:59:59"), "complete calendar days required")
    if not sources or not scope or any(set(coverage.get(d,[]))!=set(sources) for d in days):
        return unknown
    counts={d:set() for d in days}
    for r in records:
        require(r.get("day") in counts and r.get("source") in sources and r.get("canonical_id")
                and r.get("available_at") and ts(r["available_at"])<=ts(asof),
                "invalid heat evidence")
        counts[r["day"]].add(r["canonical_id"])
    baseline=sum(len(counts[d]) for d in days[:30])/30
    recent=sum(len(counts[d]) for d in days[30:])/3
    if baseline==0:return unknown
    return dict(ratio=recent/baseline,status="COVERED",scope=scope,
                baseline_daily=baseline,recent_daily=recent)


def append_milestone(journal, objective, *, case_id, milestone, snapshot, occurred_at, available_at):
    require(journal.owner in OWNERS and milestone in MILESTONES and objective.owner=="OBJECTIVE"
            and journal.timeline==objective.timeline, "milestone scope")
    now=ts(journal.clock())
    evidence=objective.get("objective",snapshot,now)
    require(ts(occurred_at)<=ts(available_at)<=now and ts(evidence["available_at"])<=ts(available_at),
            "milestone causality")
    return journal._put("milestone",case_id+":"+milestone+":"+digest(snapshot),
        dict(case_id=case_id,milestone=milestone,snapshot=snapshot,occurred_at=ts(occurred_at),
             available_at=ts(available_at)),available_at)


def classify_event(objective, item, *, event_type, topic):
    require(objective.owner=="OBJECTIVE" and event_type in EVENT_TYPES and topic in TOPICS,
            "event classification")
    require(item.get("kind")=="EVENT" and item.get("source") and item.get("version"),
            "source event required")
    return objective.objective(dict(item,event_type=event_type,topic=topic))


def watch_rule(journal, rule):
    require(journal.owner in OWNERS and all(rule.get(k) for k in
        ("id","version","entry","exit","follow","counterexample","source")), "predeclared watch rule")
    return journal._put("watch_rule",rule["id"]+":"+rule["version"],rule,journal.clock())


def watch_transition(journal, objective, *, key, rule_key, snapshot, action, reason, asof, sessions=None):
    require(journal.owner in OWNERS and objective.owner=="OBJECTIVE" and
            journal.timeline==objective.timeline and action in ("ENTER","EXIT") and reason, "watch scope")
    rule=journal.get("watch_rule",rule_key,asof)
    snap=objective.get("objective",snapshot,asof)
    require(snap["kind"]=="EVENT" and ts(snap["expiry"])>ts(asof), "event evidence required")
    require(rule["entry"] if action=="ENTER" else rule["exit"], "rule required")
    require(len(snap["symbols"])==1, "single watch symbol")
    if action=="ENTER":
        from governance_v1 import session_window
        require(sessions and len(sessions)==16 and session_window(sessions)
                and ts(asof)<at(sessions[0],"13:30:00") and len(snap["symbols"])==1, "watch sessions")
    else:
        require(sessions is None, "exit cannot change the registered window")
    return journal._put("watch_transition",key,dict(rule=rule_key,snapshot=snapshot,action=action,
        reason=reason,asof=ts(asof),sessions=sessions,symbol=snap["symbols"][0],trade_candidate=False),asof)


def watch_outcome(journal, hid, horizon, *, sessions, evidence, attribution):
    require(journal.owner in OWNERS and horizon in HORIZONS and attribution, "watch score")
    now=ts(journal.clock())
    from governance_v1 import session_window
    entry=journal.get("watch_transition",hid,now)
    require(entry["action"]=="ENTER" and entry.get("sessions")==sessions, "registered watch entry required")
    require(len(sessions)==16 and session_window(sessions) and now>=at(sessions[horizon],"13:30:00"),
            "watch not mature")
    require(evidence.get("day")==sessions[horizon] and evidence.get("symbol")==entry["symbol"]
            and evidence.get("source") and evidence.get("version") and evidence.get("available_at")
            and ts(evidence["available_at"])<=now and ts(evidence["available_at"])>=at(sessions[horizon],"13:30:00"),
            "mature evidence")
    sufficient=evidence.get("coverage_complete") is True and type(evidence.get("follow")) is bool
    outcome=("FOLLOW" if evidence["follow"] else "NO_FOLLOW") if sufficient else "UNKNOWN"
    # NO_FOLLOW becomes a failure only at D15 with adequate coverage.
    return journal._put("watch_score",hid+":"+str(horizon),dict(hid=hid,horizon=horizon,
        primary=horizon==7,outcome=outcome,failure=horizon==15 and outcome=="NO_FOLLOW",
        evidence=evidence,attribution=attribution),now)


def daily_scan(owner_journal, objective, day, snapshots, *, usage_path, reserve_tokens, quota=None, runner=None):
    """One shared objective scan per day; private model proposals never become objective facts."""
    require(owner_journal.owner in OWNERS and objective.owner=="OBJECTIVE" and
            owner_journal.timeline==objective.timeline, "scan scope")
    now=ts(owner_journal.clock())
    require(datetime.fromisoformat(now).astimezone(__import__('engine').TZ).date().isoformat()==day, "scan day")
    evidence=[objective.get("objective",k,now) for k in snapshots]
    require(evidence and all(ts(x["expiry"])>now for x in evidence), "fresh cached evidence required")
    key="daily:"+day
    require(not objective.db.execute("SELECT 1 FROM records WHERE kind='scan_attempt' AND id=?",(key,)).fetchone(),
            "daily scan already attempted")
    objective.claim("scan_attempt",key,dict(day=day,snapshots=snapshots),now)
    if runner is None:
        from ai_research_runner_v1 import run as runner
    context=dict(account=owner_journal.owner,timeline=owner_journal.timeline,event_id=key,
        available_at=now,task="INDUSTRY_OBJECTIVE_SCAN",snapshots=evidence,
        instruction="Review the cached brief and events for new verifiable evidence. Distinguish reports, "
                    "substantive events and rehashes. Return decision, reason, evidence and uncertainties. "
                    "Do not propose trades or invent sources.")
    result=runner(context,"industry",usage_path,reserve_tokens=reserve_tokens,quota=quota)
    owner_journal._put("scan_proposal",key,dict(result=result,context_sha256=digest(context)),owner_journal.clock())
    return result

def seal_recognized_baseline(journal, surface_path, event_id, decision, asof):
    """A direction-B watch entry cannot supply this read-only Surface signal proof."""
    import sqlite3
    from pathlib import Path
    require(journal.owner in OWNERS, "owner")
    db=sqlite3.connect(Path(surface_path).resolve().as_uri()+"?mode=ro",uri=True)
    try:
        row=db.execute("SELECT source,kind,symbol,received_at FROM events WHERE event_id=?",
                       (event_id,)).fetchone()
    finally:
        db.close()
    require(row and row[0] in ("P1","A","B","C") and row[1]=="signal" and row[2]
            and ts(row[3])<=ts(asof), "recognized signal required")
    require(decision.get("signal_id")==event_id and decision.get("symbol")==row[2], "signal mismatch")
    return journal.baseline(event_id,event_id,decision,asof)
