"""Local prospective paper clock. Reads existing Surface data; no network interfaces."""
import argparse
import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, date, timedelta, timezone
from pathlib import Path

from engine import ACCOUNTS, CAPITAL, TZ, at, ts, canon, digest, cents, brief_view, known_bars
from policy_close_v2 import CloseMarket
from run_four import force_open
from seal import verify, code_hash

ROOT=Path(__file__).resolve().parent

def now_stamp():
    return ts(datetime.now(timezone.utc))

def calendar_2026(first):
    """Use the repository's frozen TWSE annual calendar; no HTTP."""
    p=ROOT.parents[1]/"twse_session_gate_v1.py"
    text=p.read_text(encoding="utf-8-sig")
    section=text[text.index("EXTRAORDINARY_CLOSED_DAYS"):text.index("def _ymd")]
    closed=set(re.findall(r"\d{4}-\d{2}-\d{2}",section))
    if not closed or first[:4]!="2026":raise ValueError("2026 calendar only")
    d=date.fromisoformat(first);days=[]
    while d.year==2026:
        if d.weekday()<5 and d.isoformat() not in closed:days.append(d.isoformat())
        d+=timedelta(days=1)
    return dict(days=days,complete=True,source_ref="repo:twse_session_gate_v1.py",
                source_sha256=hashlib.sha256(text.encode()).hexdigest(),available_at=now_stamp())

def read_json(path,default):
    if not path.exists():return default
    return json.loads(path.read_text(encoding="utf-8-sig"))

def surface_signals(path,day,cutoff):
    db=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory=sqlite3.Row;db.execute("PRAGMA query_only=ON")
    try:
        out=[]
        for r in db.execute("""SELECT * FROM events WHERE kind='signal' AND source='B'
            AND trade_day=? ORDER BY received_at,event_id""",(day,)):
            try:
                signal,published,received=map(ts,(r["signal_at"],r["published_at"],r["received_at"]))
                if not signal<=published<=received<=cutoff:continue
                ctx=json.loads(r["context_json"] or "{}")
                out.append(dict(id="signal:"+r["event_id"],symbol=r["symbol"],day=day,
                    signal_at=signal,published_at=published,received_at=received,
                    price_cents=cents(ctx["recognition_price"]) if ctx.get("recognition_price") else None,
                    gain_pct=ctx.get("recognition_gain_pct"),name=ctx.get("stock_name","UNKNOWN"),
                    signal_class=ctx.get("signal_class","UNKNOWN")))
            except (KeyError,ValueError,TypeError):continue
        return out
    finally:db.close()

def own_hash():
    return digest(dict(policy=code_hash(),forward=hashlib.sha256(
        Path(__file__).read_text(encoding="utf-8-sig").encode()).hexdigest()))

def init(path,calendar,seal,slots=5,learning=None):
    if Path(path).exists():raise ValueError("new forward ledger required")
    days=calendar["days"]
    if not calendar.get("complete") or not calendar.get("source_ref") or days!=sorted(set(days)) or not days:
        raise ValueError("verified complete calendar required")
    if ts(calendar["available_at"])>now_stamp():raise ValueError("future calendar")
    sid=verify(seal,days[0],learning=learning,slots=slots)
    if now_stamp()>=at(days[0],"09:00:00"):raise ValueError("initialize before first open")
    m=CloseMarket(path,days,slots=slots)
    try:
        m.db.execute("INSERT INTO dot_config VALUES (?,?)",("timeline",canon({
            "type":"FORWARD","seal":sid,"code":own_hash(),"calendar":calendar})))
        if learning:m.import_learning(learning)
        m.db.execute("CREATE TABLE forward_seen (id TEXT PRIMARY KEY, at TEXT NOT NULL)")
        m.db.execute("CREATE TABLE forward_sessions (day TEXT PRIMARY KEY, source TEXT NOT NULL)")
        for d in days:m.db.execute("INSERT INTO forward_sessions VALUES (?,?)",(d,canon(calendar)))
        for op in ("UPDATE","DELETE"):
            m.db.execute(f"CREATE TRIGGER forward_sessions_{op} BEFORE {op} ON forward_sessions "
                         "BEGIN SELECT RAISE(ABORT,'append only'); END")
            m.db.execute(f"CREATE TRIGGER forward_seen_{op} BEFORE {op} ON forward_seen "
                         "BEGIN SELECT RAISE(ABORT,'append only'); END")
        m.checkpoint("INIT",now_stamp())
    finally:m.close()

def extend_calendar(path,calendar):
    m=CloseMarket.resume(path)
    try:
        if not calendar.get("complete") or not calendar.get("source_ref") or not calendar.get("source_sha256"):
            raise ValueError("verified calendar evidence required")
        if ts(calendar["available_at"])>now_stamp():raise ValueError("future calendar")
        days=calendar["days"]
        last=m.db.execute("SELECT MAX(day) FROM forward_sessions").fetchone()[0]
        if not days or days!=sorted(set(days)) or days[0]<=last:
            raise ValueError("only append later verified sessions")
        for d in days:m.db.execute("INSERT INTO forward_sessions VALUES (?,?)",(d,canon(calendar)))
        m.journal("SYSTEM",now_stamp(),"calendar_extension",calendar)
        m.db.commit()
    finally:m.close()

def tick(path,surface,inputs,clock=None):
    t=ts(clock) if clock else now_stamp()
    day=datetime.fromisoformat(t).astimezone(TZ).date().isoformat()
    m=CloseMarket.resume(path)
    try:
        cfg=json.loads(m.db.execute("SELECT payload FROM dot_config WHERE id='timeline'").fetchone()[0])
        m.days=[r[0] for r in m.db.execute("SELECT day FROM forward_sessions ORDER BY day")]
        if cfg["type"]!="FORWARD" or cfg["code"]!=own_hash():raise ValueError("forward policy changed")
        def seen(key):
            return m.db.execute("SELECT 1 FROM forward_seen WHERE id=?",(key,)).fetchone() is not None
        def mark(key):
            m.db.execute("INSERT INTO forward_seen VALUES (?,?)",(key,t))
        if day not in m.days:
            return "NO_VERIFIED_SESSION"
        base=Path(inputs)
        bars=read_json(base/"bars.json",[]);index=read_json(base/"index.json",[])
        briefs=read_json(base/"briefs.json",{});proofs=read_json(base/"proofs.json",[])
        proxy_status=read_json(base/"proxy_status.json",{})
        # No historical reconstruction: only current-time decisions can be recorded.
        if t>=at(day,"08:59:00") and not seen("open:"+day):
            for a in ACCOUNTS:
                force_open(m,a,day,t)
                preopen=t<at(day,"09:00:00")
                b=brief_view(briefs.get(day),day,min(t,at(day,"08:59:59"))) if preopen else None
                if a.endswith("2") and b:m.journal(a,t,"brief_archive",briefs[day])
            mark("open:"+day)
        def archived(a):
            if not a.endswith("2"):return None
            for row in m.db.execute("SELECT at,payload FROM dot_journal WHERE account=? AND kind='brief_archive' ORDER BY seq DESC",(a,)):
                v=json.loads(row[1])
                if v.get("day")==day and row[0]<at(day,"09:00:00"):
                    return brief_view(v,day,at(day,"08:59:59"))
            return None
        if at(day,"09:00:00")<=t<at(day,"13:30:00"):
            for s in surface_signals(surface,day,t):
                key="signal:"+s["id"]
                if seen(key) or s["received_at"]<at(day,"09:00:00") or s["received_at"]>=at(day,"13:30:00"):
                    continue
                for a in ACCOUNTS:
                    b=archived(a)
                    if not m.plan_entry(a,s,t,known_bars(bars,s["symbol"],day,t),b):
                        held=m.rotation_review(a,s,t,bars,b)
                        if held:pass
                    else:m.pending[a][s["symbol"]]["signal_id"]=s["id"]
                mark(key)
        # Only evidence already available at this tick is considered.
        for a in ACCOUNTS:
            for sym,p in list(m.pending[a].items()):
                phase="OPEN" if p.get("mode")=="OPEN" else "D0"
                candidates=[]
                for q in proofs:
                    if q.get("symbol")!=sym or q.get("day")!=day or q.get("phase")!=phase or q.get("action")!=p["action"]:
                        continue
                    if phase=="D0" and q.get("signal_id")!=p.get("signal_id"):continue
                    try:
                        market,known=ts(q["market_at"]),ts(q["available_at"])
                        expected=(market==at(day,"09:00:00")) if phase=="OPEN" else at(day,"09:00:00")<=market<at(day,"13:30:00")
                        if expected and p["decision_at"]<market<=known<=t and q.get("sequence_complete") is True:
                            candidates.append((market,known,q))
                    except (KeyError,ValueError,TypeError):continue
                if not candidates:
                    from surface_price_proxy_v1 import first_observed
                    status=proxy_status.get(sym)
                    if status and (phase=="OPEN" or p.get("signal_id")):
                        q=first_observed(surface, symbol=sym, day=day,
                            signal_id=p.get("signal_id"), action=p["action"],
                            decision_at=p["decision_at"], cutoff=t,
                            source_ref="surface:observations", status=status, phase=phase)
                        if q: candidates.append((q["market_at"],q["available_at"],q))
                if candidates:
                    _,_,q=min(candidates,key=lambda x:x[:2])
                    old=dict(p);status=m.execute(a,sym,t,q)
                    if status=="SIMULATED_FILL" and old.get("rotation_signal"):
                        s=old["rotation_signal"]
                        if m.rotation_buy(a,s,old.get("rotation_brief"),t):pass
                elif t>=at(day,"13:30:00") and phase=="D0":
                    m.execute(a,sym,t,None)
                elif t>=at(day,"13:30:00") and phase=="OPEN" and not seen("pending:"+a+":"+p["id"]+":"+day):
                    m.execute(a,sym,t,None)
                    mark("pending:"+a+":"+p["id"]+":"+day)
        if t>=at(day,"13:30:00"):
            for a in ACCOUNTS:
                key="close:"+a+":"+day
                if seen(key):continue
                positions=m.state(a)["positions"]
                def current(sym):
                    return any(b.get("symbol")==sym and b.get("day")==day and b.get("source_ref")
                        and b.get("available_at") and at(day,"13:30:00")<=ts(b["available_at"])<=t for b in bars)
                ix=any(r.get("day")==day and r.get("source_ref") and r.get("available_at")
                    and at(day,"13:30:00")<=ts(r["available_at"])<=t for r in index)
                ready=all(current(s) for s in positions)
                if (not ready or not ix) and t<at(day,"14:00:00"):continue
                b=archived(a)
                if ready:m.post_close(a,day,t,bars,index,b)
                else:m.journal(a,t,"close_unknown",dict(day=day,reason="缺少可驗證收盤資料"))
                pos=[]
                for sym,qty in positions.items():
                    rows=[r for r in bars if r.get("symbol")==sym and r.get("day")==day and r.get("source_ref")
                        and r.get("available_at") and at(day,"13:30:00")<=ts(r["available_at"])<=t]
                    px=cents(rows[0]["close"]) if len(rows)==1 else None
                    pos.append(dict(symbol=sym,shares=qty,price_cents=px,value_cents=None if px is None else px*qty,
                        basis_cents=m.meta[a][sym]["basis"],age=m.days.index(day)-m.days.index(m.meta[a][sym]["day"])))
                val=None if any(x["value_cents"] is None for x in pos) else sum(x["value_cents"] for x in pos)
                state=m.state(a)
                m.db.execute("INSERT INTO dot_marks VALUES (?,?,?)",(a,day,canon(dict(
                    cash_cents=state["cash_cents"],positions=pos,invested_cents=val,
                    equity_cents=None if val is None else state["cash_cents"]+val,
                    realized_cents=m.ledgers[a].performance()["realized_net_cents"]))))
                mark(key)
        if m.db.total_changes:m.checkpoint(day,t)
        return "OK"
    finally:m.close()

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ledger",required=True);p.add_argument("--surface-db",required=True)
    p.add_argument("--inputs",required=True);p.add_argument("--init-2026",action="store_true")
    p.add_argument("--seal");p.add_argument("--watch",action="store_true");p.add_argument("--learning-from")
    p.add_argument("--extend-calendar",help="append verified calendar JSON")
    p.add_argument("--heartbeat",help="local status JSON, no market or account payload")
    a=p.parse_args()
    if a.init_2026:
        if not a.seal:raise ValueError("pre-open seal required")
        local=datetime.now(TZ);first=local.date()
        if now_stamp()>=at(first.isoformat(),"09:00:00"):first+=timedelta(days=1)
        cal=calendar_2026(first.isoformat())
        init(a.ledger,cal,a.seal,learning=a.learning_from)
    if a.extend_calendar:
        extend_calendar(a.ledger,read_json(Path(a.extend_calendar),{}));return
    while True:
        try:
            result=tick(a.ledger,a.surface_db,a.inputs)
        except Exception as exc:
            if not a.watch:raise
            result="ERROR_"+type(exc).__name__
        if a.heartbeat:
            target=Path(a.heartbeat);tmp=target.with_suffix(".tmp")
            tmp.write_text(canon({"at":now_stamp(),"status":result}),encoding="utf8")
            tmp.replace(target)
        if not a.watch:print(result);break
        time.sleep(30)
if __name__=="__main__":main()

