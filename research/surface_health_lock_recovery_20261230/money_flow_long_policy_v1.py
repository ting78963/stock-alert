"""Long-lived Surface research policy using the existing collector and backfill."""
import argparse, json, os, sqlite3, subprocess, time, urllib.error
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo
from money_flow_budget_v1 import Budget
from money_flow_surface_agent_v1 import atomic_json
from money_flow_render_health_v1 import (
    health, key_load as monitor_key_load, confirm_recovery,
    WorkerHealthUnavailable, WorkerHealthUnsafe,
)
import money_flow_surface_collect_v1 as surface
import money_flow_pilot_v1 as pilot
import money_flow_stage_v1 as stage
import money_flow_quote_live_v3 as quotes
from money_flow_backfill_v1 import Backfill
import urllib.request
CLOSED_2026=frozenset(("2026-01-01","2026-02-12","2026-02-13","2026-02-16",
 "2026-02-17","2026-02-18","2026-02-19","2026-02-20","2026-02-27",
 "2026-04-03","2026-04-06","2026-05-01","2026-06-19","2026-09-25",
 "2026-09-28","2026-10-09","2026-10-26","2026-12-25","2026-10-23"))

TPE=ZoneInfo("Asia/Taipei")
UTC=timezone.utc
BASE=Path(os.environ["LOCALAPPDATA"])/"MoneyFlowResearch"
ROOT=BASE/"long-policy"
POLICY={"policy_type":"owner_approved_long_v1","premarket":300,"intraday":400,
        "offhours":450,"production_429_cap":100,"reference":"owner-approved MUSE v2",
        "account_scope":"single Surface research budget; production remains independent"}
POLICY_PATH=ROOT/"policy.json"

def load_policy(path, now):
    if Path(path).resolve()!=POLICY_PATH.resolve(): raise ValueError("policy_path")
    p=json.loads(Path(path).read_text(encoding="utf-8"))
    if p!=POLICY: raise ValueError("policy_changed")
    return p

@lru_cache(maxsize=8)
def open_day(day):
    if day.weekday()>=5:return False
    if day.year==2026:return day.isoformat() not in CLOSED_2026
    # Reuse the official TWSE holiday schedule endpoint used by the session gate.
    path=ROOT/("calendar-"+str(day.year)+".json")
    if path.exists():rows=json.loads(path.read_text(encoding="utf-8"))
    else:
        with urllib.request.urlopen("https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule",timeout=10) as r:
            raw=r.read(200001)
        if len(raw)>200000:raise ValueError("calendar_invalid")
        rows=json.loads(raw)
    dates={}
    for row in rows:
        v=str(row.get("Date","")).replace("-","").replace("/","")
        if len(v)==7 and v.isdigit():
            from datetime import date
            d=date(int(v[:3])+1911,int(v[3:5]),int(v[5:]))
            dates[d.isoformat()]=" ".join(str(x) for x in row.values()).lower()
    if not any(k.startswith(str(day.year)+"-") for k in dates):raise ValueError("calendar_year_unverified")
    if not path.exists():atomic_json(path,rows)
    text=dates.get(day.isoformat())
    return text is None or any(x in text for x in ("開始交易","恢復交易","start trading","resume trading"))

def ceiling(now):
    local=datetime.fromtimestamp(now,TPE)
    if not open_day(local.date()): return POLICY["offhours"]
    t=local.hour*60+local.minute
    if 510<=t<540:return POLICY["premarket"]
    if 540<=t<810:return POLICY["intraday"]
    return POLICY["offhours"]

def notify(message):
    # Local notification only. Never include provider responses or credentials.
    try:
        subprocess.Popen(["msg.exe","*","MoneyFlow Research: "+message],
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    except OSError:
        pass

def retry_seconds(value,now):
    if not value:return 0
    try:return max(0,float(value))
    except (ValueError,TypeError):
        try:return max(0,parsedate_to_datetime(value).timestamp()-now)
        except (ValueError,TypeError,OverflowError):return 0

class LongBudget(Budget):
    """Local rolling reservations and persistent backoff in the existing budget DB."""
    def __init__(self,path,evidence):
        super().__init__(path,evidence)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS rate_requests(seq INTEGER PRIMARY KEY,at REAL NOT NULL,
          day TEXT NOT NULL,http429 INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS rate_requests_at ON rate_requests(at);
        CREATE TABLE IF NOT EXISTS rate_state(id INTEGER PRIMARY KEY CHECK(id=1),
          cap INTEGER NOT NULL,strikes INTEGER NOT NULL,production_day TEXT,
          notified_day TEXT, saturated_day TEXT);
        INSERT OR IGNORE INTO rate_state VALUES(1,0,0,NULL,NULL,NULL);
        CREATE TABLE IF NOT EXISTS rate_alerts(at REAL,reason TEXT);
        CREATE TABLE IF NOT EXISTS rate_daily(day TEXT PRIMARY KEY,peak_ratio REAL NOT NULL,
          production_429 INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS rate_reviews(at REAL,evidence TEXT NOT NULL);
        """)
        self.last_seq=None

    def reserve(self,now):
        limit=ceiling(now)
        day=datetime.fromtimestamp(now,TPE).date().isoformat()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            last,nxt,used,blocked=self.db.execute(
                "SELECT last_clock,next_at,used,blocked_until FROM budget WHERE id=1").fetchone()
            if now<last:raise ValueError("clock_moved_backwards")
            cap=self.db.execute("SELECT cap FROM rate_state WHERE id=1").fetchone()[0]
            limit=min(limit,cap) if cap else limit
            # Include the last 60 seconds even across a day or session transition.
            count,oldest=self.db.execute(
                "SELECT count(*),min(at) FROM rate_requests WHERE at>?",(now-60,)).fetchone()
            wait=max(0,nxt-now,blocked-now,(oldest+60.001-now) if count>=limit else 0)
            if wait>0:
                if count>=limit:self.db.execute("UPDATE rate_state SET saturated_day=? WHERE id=1",(day,))
                self.db.execute("UPDATE budget SET next_at=max(next_at,?) WHERE id=1",(now+wait,))
                self.db.commit()
                return "cooldown",wait
            seq=used+1
            self.db.execute("""INSERT INTO rate_daily(day,peak_ratio) VALUES(?,?)
                ON CONFLICT(day) DO UPDATE SET peak_ratio=max(peak_ratio,excluded.peak_ratio)""",
                (day,(count+1)/limit))
            self.db.execute("INSERT INTO rate_requests(seq,at,day) VALUES(?,?,?)",(seq,now,day))
            self.db.execute("UPDATE budget SET last_clock=?,next_at=?,used=? WHERE id=1",
                            (now,now+60/limit+0.001,seq))
            self.db.commit()
            self.last_seq=seq
            return "reserved",0
        except BaseException:
            self.db.rollback()
            raise

    def on_429(self,retry_after=None,*,production=False):
        now=time.time()
        day=datetime.fromtimestamp(now,TPE).date().isoformat()
        current=ceiling(now)
        alert=None
        self.db.execute("BEGIN IMMEDIATE")
        try:
            cap,strikes,prod,notified,_=self.db.execute(
                "SELECT cap,strikes,production_day,notified_day,saturated_day FROM rate_state WHERE id=1").fetchone()
            if production:
                self.db.execute("""INSERT INTO rate_daily(day,peak_ratio,production_429) VALUES(?,0,1)
                    ON CONFLICT(day) DO UPDATE SET production_429=1""",(day,))
                if prod!=day:
                    cap=min(cap or current,100)
                    prod=day
                    alert="production_intraday_429"
                strikes=max(strikes,1)
            else:
                if self.last_seq is not None:
                    self.db.execute("UPDATE rate_requests SET http429=1 WHERE seq=?",(self.last_seq,))
                n=self.db.execute("SELECT count(*) FROM rate_requests WHERE day=? AND http429=1",(day,)).fetchone()[0]
                cap=max(1,min(current,cap or current)//2)
                if n>=3:
                    cap=min(cap,100)
                    if n==3:alert="research_three_429"
                strikes=min(strikes+1,20)
            delay=max(60,min(3600,60*2**max(0,strikes-1)),retry_seconds(retry_after,now))
            self.db.execute("UPDATE rate_state SET cap=?,strikes=?,production_day=?,notified_day=? WHERE id=1",
                            (cap,strikes,prod,day if alert else notified))
            self.db.execute("UPDATE budget SET blocked_until=max(blocked_until,?),last_clock=max(last_clock,?) WHERE id=1",
                            (now+delay,now))
            if alert:self.db.execute("INSERT INTO rate_alerts VALUES(?,?)",(now,alert))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        if alert:notify(alert)

    def review_raise(self,evidence):
        """Explicit operator review only. Missing evidence never raises the cap."""
        from datetime import date
        if not isinstance(evidence,dict) or not evidence.get("official_confirmation") or not evidence.get("backfill_saturation_reference"):
            raise ValueError("review_evidence_missing")
        refs=evidence.get("production_zero_429",{})
        today=datetime.now(TPE).date()
        days=[];d=today-timedelta(days=1)
        while len(days)<10:
            if open_day(d):days.append(d.isoformat())
            d-=timedelta(days=1)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            cap=self.db.execute("SELECT cap FROM rate_state WHERE id=1").fetchone()[0]
            if not cap:raise ValueError("no_reduced_cap")
            saturated=False
            for day in days:
                if not isinstance(refs.get(day),str) or not refs[day].strip():raise ValueError("worker_evidence_missing")
                count,errors=self.db.execute("SELECT count(*),coalesce(sum(http429),0) FROM rate_requests WHERE day=?",(day,)).fetchone()
                row=self.db.execute("SELECT peak_ratio,production_429 FROM rate_daily WHERE day=?",(day,)).fetchone()
                if not count or errors or not row or row[1]:raise ValueError("ten_clean_days_unverified")
                saturated=saturated or row[0]>=0.95
            if not saturated:raise ValueError("saturation_unverified")
            higher=next((x for x in (100,150,200,300,400,450) if x>cap),None)
            if higher is None:raise ValueError("maximum_cap")
            self.db.execute("UPDATE rate_state SET cap=?,strikes=0 WHERE id=1",(higher,))
            self.db.execute("INSERT INTO rate_reviews VALUES(?,?)",(time.time(),json.dumps(evidence,sort_keys=True)))
            self.db.commit()
            return higher
        except BaseException:
            self.db.rollback()
            raise

    def backoff(self,now,seconds=60):
        # Existing adapters use this for a generic transient backoff.
        return super().backoff(now,seconds)

class LongStage(stage.Stage):
    strict_errors=True
    def __init__(self,day):
        self.day=day
        self.db=sqlite3.connect(stage.ROOT/"stage-control.sqlite",isolation_level=None)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY,phase INTEGER,endpoint TEXT,symbol TEXT,state TEXT,at TEXT,rows INTEGER);
        CREATE TABLE IF NOT EXISTS lots(symbol TEXT PRIMARY KEY,lot INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY,v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS pilot_rows(offset INTEGER PRIMARY KEY,observed TEXT,rows TEXT);
        CREATE TABLE IF NOT EXISTS raw_responses(call_id INTEGER PRIMARY KEY,observed TEXT NOT NULL,endpoint TEXT NOT NULL,symbol TEXT NOT NULL,payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS backfill_page_offsets(day TEXT,symbol TEXT,offset INTEGER,call_id INTEGER,PRIMARY KEY(day,symbol,offset));
        """)
        self.phase=2;self.pending=None;self.last_health=0;self.last_local=0
        self.last_symbol=None;self.prefer_trade=True;self.last_rows=0;self.pending_volume=None
        self.provider=surface.FuglePages(POLICY_PATH,(ROOT/"surface-budget.sqlite").resolve(),
            pilot.key_load(),policy_loader=load_policy,before_send=self.before_send)
        used=self.provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
        base=self.state("base_used")
        count,started,maximum=self.db.execute("SELECT count(*),sum(state='started'),max(id) FROM calls").fetchone()
        if base is None:
            if count:raise ValueError("ledger_unverified")
            self.setstate("base_used",used);base=str(used)
        if int(base)+count!=used or started or (maximum is not None and maximum!=used):
            raise ValueError("ledger_unverified")
        self.collector=surface.SurfaceCollector(stage.RESEARCH)
        self.backfill=Backfill(self.collector,self.db,day)

    def local_safety(self,*,quote=False):
        if (ROOT/"emergency.stop").exists() or (stage.ROOT/"pilot.stop").exists():
            raise ValueError("stop_latched")
        load_policy(POLICY_PATH,time.time())
        if time.monotonic()-self.last_local>30 or not self.last_local:
            try:pilot.health(require_relay=True,relay_root=BASE)
            except OSError:raise ValueError("web_unhealthy") from None
            self.last_local=time.monotonic()

    def worker_health_recover(self,*,quote=False):
        marker=stage.ROOT/"worker-health.pause.json"
        def check(*,fresh=False):
            try:return health(stage.RESEARCH,fresh=fresh)
            except WorkerHealthUnsafe as exc:
                if exc.reason!="production_intraday_429":raise
                self.provider.budget.on_429(production=True)
                raise WorkerHealthUnavailable("production_429_backoff") from None
        def paused():
            if not marker.exists():return False
            x=json.loads(marker.read_text(encoding="utf-8"))
            if x.get("status") not in ("paused","recovered"):raise ValueError("invalid_health_pause")
            return x["status"]=="paused"
        def save(status,reason,successes):
            atomic_json(marker,{"status":status,"reason":reason,"consecutive_successes":successes,
                                "at":datetime.now(UTC).isoformat()})
        return confirm_recovery(check,lambda:self.local_safety(),paused,save)

    def wait_budget(self):
        nxt,blocked=self.provider.budget.db.execute(
            "SELECT next_at,blocked_until FROM budget WHERE id=1").fetchone()
        return time.time()>=max(nxt,blocked)

    def fetch(self,symbol,day,offset):
        return self._fetch(symbol,day,offset)

    def eligible(self):
        now=datetime.now(UTC).isoformat(timespec="microseconds")
        return [r[0] for r in self.collector.pipeline.db.execute(
            """SELECT DISTINCT symbol FROM events WHERE trade_day=? AND kind='signal'
            AND source IN ('P1','A','B','C') AND received_at<=? AND symbol IS NOT NULL""",(self.day,now))]

    def tick(self):
        self.guard(quote=True)
        local=datetime.now(TPE)
        if local.date().isoformat()!=self.day: return "day_changed"
        symbols=self.eligible()
        t=local.hour*60+local.minute
        trading=open_day(local.date()) and 540<=t<810
        if not self.wait_budget():return "budget_wait"
        if trading:
            # Alternate due quotes with trade pages; trade data is always ahead of backfill.
            if not self.prefer_trade:
                symbol=quotes.due(self.db,self.collector.pipeline.db,self.day,symbols,datetime.now(UTC))
                if symbol:
                    self.prefer_trade=True
                    return self.quote_step(symbol)
            self.prefer_trade=False
            self.pending_volume=None
            before=self.provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
            result=self.collector.step(datetime.now(UTC),self)
            after=self.provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
            if result=="unknown":raise ValueError("collector_unknown")
            if after>before and self.pending_volume is not None:
                self.finished(self.last_rows)
                symbol,volume=self.pending_volume
                self.setstate("volume:"+symbol,json.dumps(volume))
            if result!="idle":return result
            return self.backfill_step()
        if t>=810 and open_day(local.date()):
            if t<819:
                symbol=quotes.due(self.db,self.collector.pipeline.db,self.day,symbols,datetime.now(UTC),final=True)
                if symbol:return self.quote_step(symbol)
            # Obtain a verified lot only for a real eligible stock that needs recovery.
            for symbol in sorted(symbols):
                if self.db.execute("SELECT 1 FROM lots WHERE symbol=?",(symbol,)).fetchone():continue
                done=self.collector.pipeline.db.execute(
                    "SELECT state FROM surface_backfill_jobs WHERE day=? AND symbol=?",(self.day,symbol)).fetchone()
                if done and done[0]=="exhausted_as_of":continue
                self.lot(symbol)
                return "lot_saved"
            return self.backfill_step(closed=True)
        return "idle"

    def failed_attempt(self,reason):
        self.db.execute("UPDATE calls SET state=? WHERE state='started'",("failed_"+reason,))
        # An attempted HTTP request remains charged even when it failed.

def bind_day(day):
    root=ROOT/"days"/day.replace("-","")
    root.mkdir(parents=True,exist_ok=True)
    pilot.DAY=day;pilot.ROOT=root
    pilot.CREDENTIAL_ROOT=BASE/"controlled-pilot-20261221"
    pilot.POLICY={**POLICY,"quote_close_grace":True,"trade_backfill_close_grace":True}
    pilot.policy_loader=load_policy
    stage.DAY=day;stage.ROOT=root;stage.RESEARCH=BASE/"research.sqlite"
    return root

def recovery_guard():
    # Preserve manual stops, persistent budget/backoff and all non-health locks.
    load_policy(POLICY_PATH,time.time())
    day=datetime.now(TPE).date().isoformat().replace("-","")
    if ((BASE/"controlled-pilot-20261221"/"pilot.stop").exists()
            or (ROOT/"days"/day/"pilot.stop").exists()):
        raise ValueError("manual_stop")


def recover_health_stop():
    from money_flow_health_stop_recovery_v1 import recover, append_event
    def emit(root,event,**details):
        append_event(root,event,**details)
        if event=="health_stop_wait":
            atomic_json(ROOT/"status.json",{"state":"health_recovery_wait",
                "day":datetime.now(TPE).date().isoformat(),"at":datetime.now(UTC).isoformat()})
    return recover(ROOT, health=lambda:health(stage.RESEARCH,fresh=True),
                   guard=recovery_guard,emit=emit)


def run():
    load_policy(POLICY_PATH,time.time())
    pilot.CREDENTIAL_ROOT=BASE/"controlled-pilot-20261221"
    pilot.key_load();monitor_key_load()
    # The original 12/22 collector and its audit records remain untouched.
    surface.Budget=LongBudget
    last_finalized=None
    while True:
        if (ROOT/"emergency.stop").exists():
            if not recover_health_stop():return
        today=datetime.now(TPE).date().isoformat()
        if today!=last_finalized:
            db=sqlite3.connect(BASE/"research.sqlite")
            try:
                db.execute("""UPDATE surface_backfill_jobs SET state='unavailable_after_date'
                    WHERE day<? AND state IN ('pending','recovered')""",(today,))
                db.commit()
            finally:db.close()
            last_finalized=today
        day=datetime.now(TPE).date().isoformat()
        bind_day(day)
        db=sqlite3.connect((BASE/"research.sqlite").resolve().as_uri()+"?mode=ro",uri=True)
        try:
            symbols={r[0] for r in db.execute("""SELECT DISTINCT symbol FROM events WHERE trade_day=?
                AND kind='signal' AND source IN ('P1','A','B','C') AND symbol IS NOT NULL""",(day,))}
            done={r[0] for r in db.execute("SELECT symbol FROM surface_backfill_jobs WHERE day=? AND state='exhausted_as_of'",(day,))}
        finally:db.close()
        local=datetime.now(TPE);t=local.hour*60+local.minute
        if not symbols or (t>=819 and symbols<=done) or not open_day(local.date()):
            atomic_json(ROOT/"status.json",{"state":"idle","day":day,"at":datetime.now(UTC).isoformat()})
            time.sleep(30);continue
        atomic_json(ROOT/"status.json",{"state":"running","day":day,"at":datetime.now(UTC).isoformat()})
        s=None
        try:
            s=LongStage(day)
            while datetime.now(TPE).date().isoformat()==day:
                result=s.tick()
                if time.monotonic()-getattr(s,"status_at",0)>30:
                    atomic_json(ROOT/"status.json",{"state":"running","day":day,"at":datetime.now(UTC).isoformat()})
                    s.status_at=time.monotonic()
                if result=="idle" and datetime.now(TPE).hour*60+datetime.now(TPE).minute>=819:break
                time.sleep(0.25 if result in ("page_saved","backfill_page","lot_saved","quote_saved") else 2)
                if (ROOT/"emergency.stop").exists():break
        except Exception as exc:
            reason=str(exc)
            if s:s.failed_attempt("429" if reason=="provider_http_429" else "unavailable")
            # An external stop must remain intact and go through the same gate.
            if (ROOT/"emergency.stop").exists():continue
            if reason in ("provider_http_429","provider_transport_error","web_unhealthy","relay_unhealthy") or reason.startswith("provider_http_5"):
                time.sleep(30)
            elif isinstance(exc,WorkerHealthUnavailable):
                time.sleep(30)
            else:
                atomic_json(ROOT/"emergency.stop",{"at":datetime.now(UTC).isoformat(),
                    "health_reason":getattr(exc,"reason",None) if isinstance(exc,WorkerHealthUnsafe) else None,
                    "reason":reason if reason in ("provider_http_401","provider_http_403","worker_health_unsafe",
                        "backfill_volume","backfill_order","backfill_duplicate","ledger_unverified",
                        "collector_unknown","stop_latched") else "safety_unverified"})
                atomic_json(ROOT/"status.json",{"state":"safety_stop","day":day,"at":datetime.now(UTC).isoformat()})
                notify("research safety stop")
                if isinstance(exc,WorkerHealthUnsafe) and reason=="worker_health_unsafe":
                    continue
                return
        finally:
            if s:s.close()

if __name__=="__main__":
    try:run()
    except Exception:raise SystemExit("LONG_POLICY_STOPPED") from None

