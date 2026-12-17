"""Point-in-time research candidate cohort. No orders, ranking or network.
All recognized symbols, including those with missing data, remain in the cohort.
"""
from datetime import datetime, date, time, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from money_flow_signal_archive_v1 import stamp, canonical, TPE
from money_flow_chart_v1 import NORMALIZATION, GROUP_VERSION

MAX_CANDIDATES=2500
MAX_EVENTS=10000

def _cohort(db,day,cutoff):
    d=date.fromisoformat(day)
    if d.isoformat()!=day:raise ValueError("invalid trading day")
    cutoff=stamp(cutoff)
    t=datetime.fromisoformat(cutoff).astimezone(TPE)
    if d>t.date():raise ValueError("future trading day")
    start=datetime.combine(d,time(9),TPE)
    close=datetime.combine(d,time(13,30),TPE)
    target=min(close,t.replace(second=0,microsecond=0)-timedelta(minutes=1))
    # Never create a current-day finished minute before the opening.
    target_key=stamp(target) if target>=start else None
    rows=db.execute("""SELECT event_id,source,signal_at,published_at,received_at,symbol,context_json,digest
      FROM events WHERE trade_day=? AND kind='signal' AND symbol IS NOT NULL
      AND signal_at<=? AND received_at<=? AND (published_at IS NULL OR published_at<=?)
      ORDER BY symbol,received_at,event_id LIMIT ?""",(day,cutoff,cutoff,cutoff,MAX_EVENTS+1)).fetchall()
    if len(rows)>MAX_EVENTS:raise ValueError("candidate event capacity exceeded; no partial cohort")
    candidates={}
    for r in rows:
        entry=candidates.setdefault(r["symbol"],{"symbol":r["symbol"],"signals":[]})
        entry["signals"].append({"id":r["event_id"],"source":r["source"],"signal_at":r["signal_at"],
            "published_at":r["published_at"],"received_at":r["received_at"],"digest":r["digest"],
            "context":json.loads(r["context_json"]) if r["context_json"] else None})
    if len(candidates)>MAX_CANDIDATES:raise ValueError("candidate capacity exceeded; no partial cohort")
    for symbol,c in candidates.items():
        c.update(flow=None,flow_known_at=None,quote=None,flow_ready=False)
        if target_key is not None:
            row=db.execute("""SELECT cutoff,payload FROM flow_group_chart
                 WHERE symbol=? AND minute=? AND cutoff<=? ORDER BY cutoff DESC LIMIT 1""",
                 (symbol,target_key,cutoff)).fetchone()
            if row:
                payload=json.loads(row["payload"])
                c["flow"]=payload
                c["flow_known_at"]=row["cutoff"]
                # Old normalization or incomplete windows must not be treated as ready.
                c["flow_ready"]=(payload.get("normalization")==NORMALIZATION
                    and payload.get("version")==GROUP_VERSION and payload.get("status")=="complete"
                    and all(payload.get("groups",{}).get(k,{}).get("trend",{}).get("trend_complete") is True
                            for k in ("large","small")))
        raw=db.execute("""SELECT market_at,observed_at,price,raw_bid,raw_ask,raw_unit,source
             FROM flow_raw_quotes WHERE symbol=? AND market_at>=? AND market_at<?
             AND market_at<=? AND observed_at<=? ORDER BY market_at DESC,observed_at DESC LIMIT 1""",
             (symbol,stamp(start),stamp(close+timedelta(minutes=1)),cutoff,cutoff)).fetchone()
        if raw:c["quote"]=dict(raw)
    return {"schema":"dot-candidate-cohort-v1","day":day,"cutoff":cutoff,"target_minute":target_key,
            "count":len(candidates),"items":list(candidates.values())}

def read_candidates(path,*,day,cutoff=None):
    now=stamp(datetime.now(timezone.utc))
    cutoff=stamp(cutoff) if cutoff is not None else now
    if cutoff>now:raise ValueError("future cutoff")
    db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory=sqlite3.Row
    try:
        db.execute("BEGIN")
        return _cohort(db,day,cutoff)
    finally:
        db.close()

def capture_cohort(archive,*,cohort_id,day,mode,cutoff=None):
    """Freeze the entire decision universe, not just stocks selected for paper buys."""
    if not isinstance(cohort_id,str) or not cohort_id.strip():raise ValueError("cohort identity required")
    if mode=="live_paper":
        if cutoff is not None:raise ValueError("live uses actual current time")
        effective=stamp(datetime.now(timezone.utc))
        if day!=datetime.fromisoformat(effective).astimezone(TPE).date().isoformat():
            raise ValueError("live cohort must be current session")
    elif mode=="offline_replay":
        if cutoff is None:raise ValueError("explicit replay cutoff required")
        effective=stamp(cutoff)
        if effective>stamp(datetime.now(timezone.utc)):raise ValueError("future replay cutoff")
    else:raise ValueError("explicit simulation mode required")
    db=archive.db
    db.execute("""CREATE TABLE IF NOT EXISTS dot_cohorts (
        cohort_id TEXT PRIMARY KEY, day TEXT NOT NULL, mode TEXT NOT NULL,
        cutoff TEXT NOT NULL, payload TEXT NOT NULL)""")
    db.execute("BEGIN IMMEDIATE")
    try:
        old=db.execute("SELECT day,mode,cutoff,payload FROM dot_cohorts WHERE cohort_id=?",(cohort_id,)).fetchone()
        if old:
            if old["day"]!=day or old["mode"]!=mode or (mode=="offline_replay" and old["cutoff"]!=effective):
                raise ValueError("immutable cohort conflict")
            db.commit()
            return json.loads(old["payload"])
        payload=_cohort(db,day,effective)
        payload.update(cohort_id=cohort_id,mode=mode)
        db.execute("INSERT INTO dot_cohorts VALUES (?,?,?,?,?)",(cohort_id,day,mode,effective,canonical(payload)))
        db.commit()
        return payload
    except BaseException:
        db.rollback()
        raise
