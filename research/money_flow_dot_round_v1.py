"""Immutable DOT round choices and independent forward-price benchmark.
No strategy, broker, order submission, network or auto-scheduling.
"""
from datetime import datetime, timedelta, time, timezone
from decimal import Decimal
import json
from money_flow_signal_archive_v1 import stamp,canonical,TPE

def init_rounds(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS dot_rounds (
        round_id TEXT PRIMARY KEY, cohort_id TEXT NOT NULL, account TEXT NOT NULL,
        mode TEXT NOT NULL, decided_at TEXT NOT NULL, strategy_version TEXT NOT NULL,
        payload TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS dot_paper_links (
        account TEXT, round_id TEXT, symbol TEXT, decision_id TEXT NOT NULL,
        PRIMARY KEY(account,round_id,symbol), UNIQUE(account,decision_id));
      CREATE TABLE IF NOT EXISTS dot_benchmarks (
        round_id TEXT, horizon_minutes INTEGER, cutoff TEXT, payload TEXT NOT NULL,
        PRIMARY KEY(round_id,horizon_minutes,cutoff));
    """)

def _clock(mode,as_of):
    now=stamp(datetime.now(timezone.utc))
    if mode=="live_paper":
        if as_of is not None:raise ValueError("live uses actual current time")
        return now
    if mode!="offline_replay" or as_of is None:raise ValueError("explicit replay cutoff required")
    t=stamp(as_of)
    if t>now:raise ValueError("future replay cutoff")
    return t

def record_round(archive,*,round_id,cohort_id,account,strategy_version,choices,as_of=None):
    """One explicit BUY/SELL/SKIP per candidate, including missing data."""
    if not all(isinstance(x,str) and x.strip() for x in (round_id,cohort_id,account,strategy_version)):
        raise ValueError("missing round identity")
    if not isinstance(choices,list):raise ValueError("explicit choices required")
    db=archive.db
    init_rounds(db)
    db.execute("BEGIN IMMEDIATE")
    try:
        co=db.execute("SELECT * FROM dot_cohorts WHERE cohort_id=?",(cohort_id,)).fetchone()
        acct=db.execute("SELECT mode FROM paper_accounts WHERE account=?",(account,)).fetchone()
        if not co or not acct or co["mode"]!=acct["mode"]:raise ValueError("cohort/account mode mismatch")
        mode=co["mode"];when=_clock(mode,as_of)
        universe=json.loads(co["payload"])
        all_symbols={c["symbol"]:c for c in universe["items"]}
        normalized={}
        for choice in choices:
            if not isinstance(choice,dict) or set(choice)!={"symbol","signal_id","action","shares","reason"}:
                raise ValueError("invalid choice fields")
            symbol=choice["symbol"]; action=choice["action"]; shares=choice["shares"]
            if symbol not in all_symbols or symbol in normalized:raise ValueError("unknown or duplicate symbol")
            if choice["signal_id"] not in {s["id"] for s in all_symbols[symbol]["signals"]}:
                raise ValueError("signal not in frozen candidate")
            if action not in {"BUY","SELL","SKIP"} or type(shares) is not int or (
                shares!=0 if action=="SKIP" else shares<=0):
                raise ValueError("invalid action/size")
            if not isinstance(choice["reason"],str) or not choice["reason"].strip() or len(choice["reason"])>4096:
                raise ValueError("explicit bounded reason required")
            if action!="SKIP" and not all_symbols[symbol]["flow_ready"]:
                raise ValueError("fund-flow evidence not ready")
            normalized[symbol]=choice
        if set(normalized)!=set(all_symbols):raise ValueError("missing candidate decision")
        payload=canonical({"choices":[normalized[s] for s in sorted(normalized)]})
        old=db.execute("SELECT * FROM dot_rounds WHERE round_id=?",(round_id,)).fetchone()
        if old:
            if (old["cohort_id"],old["account"],old["strategy_version"],old["payload"])!=(cohort_id,account,strategy_version,payload) or (mode=="offline_replay" and old["decided_at"]!=when):
                raise ValueError("immutable round conflict")
            db.commit();return False
        if when<co["cutoff"] or datetime.fromisoformat(when).astimezone(TPE).date().isoformat()!=co["day"]:
            raise ValueError("decision outside frozen cohort session")
        latest=db.execute("SELECT MAX(decided_at) FROM dot_rounds WHERE account=?",(account,)).fetchone()[0]
        if latest and when<latest:raise ValueError("cannot backdate round")
        db.execute("INSERT INTO dot_rounds VALUES (?,?,?,?,?,?,?)",
                   (round_id,cohort_id,account,mode,when,strategy_version,payload))
        db.commit();return True
    except BaseException:
        db.rollback();raise

def verify_paper_choice(db,*,round_id,account,mode,now,signal_id,symbol,action,shares,reason,strategy_version,minute_keys):
    """Called inside the paper ledger transaction; return frozen cutoff, not now."""
    r=db.execute("SELECT * FROM dot_rounds WHERE round_id=?",(round_id,)).fetchone()
    if not r or r["account"]!=account or r["mode"]!=mode or r["strategy_version"]!=strategy_version or r["decided_at"]>now:
        raise ValueError("invalid round binding")
    co=db.execute("SELECT * FROM dot_cohorts WHERE cohort_id=?",(r["cohort_id"],)).fetchone()
    if datetime.fromisoformat(now).astimezone(TPE).date().isoformat()!=co["day"]:
        raise ValueError("round has expired")
    expected={"symbol":symbol,"signal_id":signal_id,"action":action,"shares":shares,"reason":reason}
    choices=json.loads(r["payload"])["choices"]
    if expected not in choices or action=="SKIP":raise ValueError("not a selected paper action")
    target=json.loads(co["payload"])["target_minute"]
    if target is None or max(minute_keys)!=target:
        raise ValueError("paper evidence must end at frozen cohort minute")
    earliest=stamp(datetime.fromisoformat(target)-timedelta(minutes=9))
    if min(minute_keys)<earliest:raise ValueError("paper evidence outside frozen trend window")
    return co["cutoff"]

def _minute_close(store,symbol,minute,cutoff):
    snap=store.snapshot(symbol,minute,cutoff)
    if snap["status"]!="complete":return None
    a,b,c=map(stamp,(minute,minute+timedelta(minutes=1),cutoff))
    r=store.db.execute("""SELECT o.price,o.traded,o.observed,o.serial,o.revision FROM observations o
        WHERE o.symbol=? AND o.traded>=? AND o.traded<? AND o.observed<=?
        AND NOT EXISTS (SELECT 1 FROM observations n WHERE n.symbol=o.symbol AND n.day=o.day
             AND n.serial=o.serial AND n.revision>o.revision AND n.observed<=?)
        ORDER BY o.traded DESC,o.serial DESC LIMIT 1""",(symbol,a,b,c,c)).fetchone()
    if not r:return None # total zero is valid flow, not a trade price
    return dict(zip(("price","market_at","observed_at","serial","revision"),r))

def capture_benchmark(archive,market,*,round_id,horizon_minutes,cutoff):
    """Same objective future close-to-close metric for EVERY stock, not a fill/P&L.
    Start = first whole minute after recorded decision; no forward data in choices.
    """
    if type(horizon_minutes) is not int or not 1<=horizon_minutes<=270:
        raise ValueError("explicit intraday horizon required")
    c=stamp(cutoff)
    if c>stamp(datetime.now(timezone.utc)):raise ValueError("future outcome cutoff")
    db=archive.db
    init_rounds(db)
    db.execute("BEGIN IMMEDIATE")
    try:
        r=db.execute("SELECT * FROM dot_rounds WHERE round_id=?",(round_id,)).fetchone()
        if not r or c<r["decided_at"]:raise ValueError("invalid round/cutoff")
        old=db.execute("SELECT payload FROM dot_benchmarks WHERE round_id=? AND horizon_minutes=? AND cutoff=?",
                       (round_id,horizon_minutes,c)).fetchone()
        if old:
            db.commit();return json.loads(old["payload"])
        start=datetime.fromisoformat(r["decided_at"]).astimezone(TPE).replace(second=0,microsecond=0)+timedelta(minutes=1)
        end=start+timedelta(minutes=horizon_minutes)
        within=(start.date()==end.date() and time(9)<=start.time() and end.time()<=time(13,30))
        items=[]
        for choice in json.loads(r["payload"])["choices"]:
            entry=exit_price=None
            status="OUTSIDE_SESSION" if not within else "PENDING"
            ret=None
            if within and end+timedelta(minutes=1)<=datetime.fromisoformat(c):
                entry=_minute_close(market,choice["symbol"],start,datetime.fromisoformat(c))
                exit_price=_minute_close(market,choice["symbol"],end,datetime.fromisoformat(c))
                status="KNOWN" if entry and exit_price else "UNKNOWN"
                if status=="KNOWN":ret=str(Decimal(exit_price["price"])/Decimal(entry["price"])-1)
            items.append(dict(symbol=choice["symbol"],action=choice["action"],status=status,
                              start=entry,end=exit_price,price_return=ret))
        result={"round_id":round_id,"horizon_minutes":horizon_minutes,"cutoff":c,
                "benchmark":"gross-close-to-close-v1","start_minute":stamp(start),"end_minute":stamp(end),"items":items}
        db.execute("INSERT INTO dot_benchmarks VALUES(?,?,?,?)",(round_id,horizon_minutes,c,canonical(result)))
        db.commit();return result
    except BaseException:
        db.rollback();raise
