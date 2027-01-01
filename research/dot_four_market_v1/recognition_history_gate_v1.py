"""Optional recognition-history journal adapter. Never changes candidate selection."""
from engine import at, ts, digest
from governance_v1 import require
from recognition_history_v1 import verify_history

def key(account, signal_id):
    require(account in ("A2","B2"),"account")
    return digest(["recognition-history","FORWARD",account,signal_id])

def append_once(dispatch, ident, stage, body):
    old=dispatch.get(ident,stage)
    if old is not None:
        require(old==body,"history journal conflict")
        return
    dispatch.add(ident,stage,body)

def record_context(dispatch, account, signal, history):
    verify_history(history,signal["symbol"],signal["received_at"])
    ident=key(account,signal["id"])
    append_once(dispatch,ident,"HISTORY",dict(signal_id=signal["id"],history=history))
    return ident

def record_decision(dispatch, ident, action, reason, run_id=None):
    append_once(dispatch,ident,"HISTORY_DECISION",dict(action=action,reason=reason,run_id=run_id))

def record_mature(dispatch, account, signal_id, horizon, sessions, evidence, now):
    """Append existing #125 outcome evidence, never recalculate or alter a decision."""
    ident=key(account,signal_id)
    require(dispatch.get(ident,"HISTORY") and horizon in (3,7,15),"history context required")
    require(len(sessions)>horizon and sessions==sorted(set(sessions)),"verified sessions")
    day=sessions[horizon]
    import json
    history=dispatch.get(ident,"HISTORY")
    require(sessions[0]==__import__("datetime").datetime.fromisoformat(history["history"]["asof"]).astimezone(__import__("engine").TZ).date().isoformat(), "signal session mismatch")
    require(evidence.get("signal_id")==signal_id and evidence.get("symbol")==history["history"]["symbol"]
            and evidence.get("horizon")==horizon and evidence.get("version"), "outcome identity")
    require(ts(now)>=at(day,"13:30:00") and evidence.get("day")==day
            and evidence.get("source_ref") and evidence.get("sha256")
            and evidence.get("available_at") and at(day,"13:30:00")<=ts(evidence["available_at"])<=ts(now),
            "mature evidence required")
    append_once(dispatch,ident,"HISTORY_D"+str(horizon),evidence)

def sync_mature(dispatch, calendar, now, provider):
    """Consume already calculated, available #125 outcomes for recorded signals only."""
    import json
    from datetime import datetime
    from engine import TZ
    require(calendar==sorted(set(calendar)),"verified calendar")
    for ident,body in dispatch.db.execute("SELECT key,body FROM attempts WHERE stage='HISTORY'").fetchall():
        h=json.loads(body); day=datetime.fromisoformat(h["history"]["asof"]).astimezone(TZ).date().isoformat()
        if day not in calendar:continue
        start=calendar.index(day); sessions=calendar[start:start+16]
        for n in (3,7,15):
            if len(sessions)<=n or ts(now)<at(sessions[n],"13:30:00") or dispatch.get(ident,"HISTORY_D"+str(n)):
                continue
            evidence=provider(h["signal_id"],h["history"]["symbol"],n,sessions[n],now)
            if evidence is None:continue
            require(evidence.get("signal_id")==h["signal_id"] and evidence.get("symbol")==h["history"]["symbol"]
                    and evidence.get("horizon")==n and evidence.get("version")
                    and evidence.get("day")==sessions[n] and evidence.get("source_ref")
                    and evidence.get("sha256") and evidence.get("available_at")
                    and at(sessions[n],"13:30:00")<=ts(evidence["available_at"])<=ts(now),
                    "mature evidence required")
            append_once(dispatch,ident,"HISTORY_D"+str(n),evidence)
