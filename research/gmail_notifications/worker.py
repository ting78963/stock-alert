"""Off-by-default observer of existing successful LINE receipts.
No LINE callbacks, network market-data calls, historical jobs or shared writes.
"""
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3
import time
from datetime import datetime,timedelta,timezone
from zoneinfo import ZoneInfo

from f15_eod_signal_report import flex_messages
from research.gmail_flex_preview.receipts import card_from_receipt
from .messages import message
from .transport import Gmail, SendFailure, TokenFailure

TPE=ZoneInfo("Asia/Taipei")
WINDOW=timedelta(hours=36)
DAY_LIMIT=2
POLL=15
BATCH=4

def stamp(raw):
    try:
        x=datetime.fromisoformat(raw)
        return x.astimezone(timezone.utc) if x.tzinfo else None
    except (ValueError,TypeError):
        return None

def identity(*parts):
    return hashlib.sha256(json.dumps(parts,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()

def read(path,limit):
    try:
        with path.open("rb") as f:
            raw=f.read(limit+1)
        obj=json.loads(raw) if len(raw)<=limit else None
        return obj if isinstance(obj,dict) else {}
    except (OSError,ValueError):
        return {}

class Ledger:
    def __init__(self,path,now):
        self.db=sqlite3.connect(path,timeout=2)
        self.db.execute("PRAGMA cache_size=-128")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS mail(k TEXT PRIMARY KEY, status TEXT NOT NULL, attempts INTEGER NOT NULL,
          created REAL NOT NULL, after_at REAL NOT NULL, detail TEXT);""")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO meta VALUES('first_start',?)",(now.isoformat(),))
            # A killed worker could have POSTed successfully. Never blindly resend.
            self.db.execute("UPDATE mail SET status='uncertain',detail='worker_restarted_during_send' WHERE status='sending'")
        self.first_start=stamp(self.db.execute("SELECT v FROM meta WHERE k='first_start'").fetchone()[0])
        if self.first_start is None:
            raise ValueError("unreadable activation marker")

    def due(self,key,now):
        record=self.db.execute("SELECT status,attempts,after_at FROM mail WHERE k=?",(key,)).fetchone()
        if record is None:return 0
        state,n,after_at=record
        return n if state=="retry" and now>=after_at and n<5 else None

    def claim(self,key,now,attempt):
        with self.db:
            self.db.execute("""INSERT INTO mail VALUES(?, 'sending', ?, ?, 0, NULL)
              ON CONFLICT(k) DO UPDATE SET status='sending',attempts=excluded.attempts,detail=NULL""",
              (key,attempt,now))

    def finish(self,key,status,detail,after_at=0):
        with self.db:
            self.db.execute("UPDATE mail SET status=?,detail=?,after_at=? WHERE k=?",
                            (status,detail,after_at,key))

    def collect(self,now):
        # Keep unresolved uncertainty for manual reconciliation; never auto-reset.
        with self.db:
            self.db.execute("DELETE FROM mail WHERE created<? AND status NOT IN ('uncertain','sending')",
                            (now-7*86400,))

class Worker:
    def __init__(self, root, vcp_root, ledger, transport, activation):
        self.root,self.vcp_root,self.ledger,self.transport=root,vcp_root,ledger,transport
        self.activation=max(activation,ledger.first_start)
        self.oauth_wait=0
        self.gc_day=None

    def eligible(self,value,day,now):
        return (value is not None and max(self.activation,now-WINDOW)<value<=now and
                day>=self.activation.astimezone(TPE).date().isoformat())

    def receipt(self,e,day,sid,now):
        if e.get("line_sent") is not True or e.get("date")!=day or str(e.get("stock_id"))!=sid:
            return
        cls=e.get("signal_class")
        # Signal event timestamp constrains migration/manual retries of old events.
        raw=e.get("recognition_time")
        try:
            known=datetime.fromisoformat(f"{day}T{e.get('live_known_time') or raw}").replace(tzinfo=TPE)
        except (TypeError,ValueError):
            return
        sent=stamp(e.get("line_sent_at_utc") if cls!="VCP" else e.get("line_success_at_taipei"))
        if not self.eligible(sent,day,now) or known<self.activation or not raw:
            return
        return identity("live",day,sid,cls,str(raw)[:5]),e

    def candidates(self,now):
        d=now.astimezone(TPE).date()
        days=[(d-timedelta(days=i)).isoformat() for i in range(DAY_LIMIT)]
        eod=self.root/"f15_eod"
        registry=read(eod/"sent_registry.json",512*1024)
        dates=registry.get("dates")
        if not isinstance(dates,dict): dates={}
        for day in days:
            # Confirm the whole LINE report, not merely an archived draft.
            confirmation=dates.get(day)
            if (isinstance(confirmation,dict) and type(confirmation.get("total")) is int
                    and confirmation["total"]>0 and self.eligible(stamp(confirmation.get("sent_at_taipei")),day,now)):
                # One page at a time to the transport. An empty or inconsistent archive is not an event.
                report=read(eod/f"{day}.json",2*1024*1024)
                if (report.get("date")==day and report.get("total")==confirmation["total"]
                        and isinstance(report.get("rows"),list) and len(report["rows"])==confirmation["total"]):
                    try:pages=flex_messages(report,include_rows=True)
                    except (KeyError,TypeError,ValueError,RuntimeError):
                        pages=()
                        print("[GMAIL] invalid F15 report; intraday polling continues",flush=True)
                    for n,(card,rows) in enumerate(pages,1):
                        yield identity("eod",day,n),day,card,rows,n,len(pages)
            base=self.root/"b_live_runner_v2_p1"/day
            if base.is_dir():
                for folder in base.iterdir():
                    if not folder.is_dir():continue
                    for name,schema in (("p1_signal_event.json","b_signal_event_v2"),("signal_event.json","b_signal_event_v1")):
                        e=read(folder/name,256*1024)
                        if e.get("schema")!=schema:continue
                        match=self.receipt(e,day,folder.name,now)
                        if match:
                            yield match[0],day,None,[match[1]],None,None
            for v in read(self.vcp_root/f"{day}.json",1024*1024).values():
                if not isinstance(v,dict) or v.get("schema")!="vcp_signal_event_v1":continue
                match=self.receipt(v,day,str(v.get("stock_id")),now)
                if match:
                    yield match[0],day,None,[match[1]],None,None

    def poll(self,now):
        ts=now.timestamp()
        if self.gc_day!=now.date():
            self.ledger.collect(ts)
            self.gc_day=now.date()
        if ts<self.oauth_wait:return 0
        attempts=0
        for key,day,card,rows,page,pages in self.candidates(now):
            prev=self.ledger.due(key,ts)
            if prev is None:continue
            if card is None: card=card_from_receipt(rows[0])
            if card is None:continue
            try:
                msg=message(card,rows,day=day,sender=self.transport.sender,
                            recipient=self.transport.recipient,job=key,page=page,pages=pages)
            except Exception:
                self.ledger.claim(key,ts,prev+1)
                self.ledger.finish(key,"rejected","invalid_flex")
                print(f"[GMAIL] {key[:12]} rejected invalid_flex",flush=True)
                continue
            try:
                token=self.transport.access()
            except TokenFailure:
                self.oauth_wait=ts+300
                print("[GMAIL] OAuth refresh unavailable; no message submitted",flush=True)
                break
            self.ledger.claim(key,ts,prev+1)
            attempts+=1
            try:
                provider_id=self.transport.send(msg,token)
            except SendFailure as err:
                state="rejected" if err.state=="retry" and prev+1>=5 else err.state
                self.ledger.finish(key,state,err.reason,ts+min(1800,60*2**prev))
                print(f"[GMAIL] {key[:12]} {state} {err.reason}",flush=True)
                if err.reason in ("http_429","http_401"):
                    self.oauth_wait=ts+60
                    break
            else:
                self.ledger.finish(key,"sent",provider_id)
                print(f"[GMAIL] {key[:12]} accepted",flush=True)
            if attempts>=BATCH:break
        return attempts

def run():
    """Existing Worker only. Fixed self-recipient, env secrets, durable private state."""
    if os.environ.get("GMAIL_NOTIFICATIONS_ENABLED")!="1":return
    root_raw=os.environ.get("PRODUCTION_STATE_DIR")
    root=Path(root_raw) if root_raw else Path("/var/data/stock-alert")
    # Do not accidentally start with a fresh ledger on Render's ephemeral filesystem.
    try:
        mounted=any(line.split()[4]=="/var/data" for line in Path("/proc/self/mountinfo").read_text().splitlines())
    except (OSError,IndexError):
        mounted=False
    if not root.resolve().is_relative_to(Path("/var/data")) or not (os.path.ismount("/var/data") or mounted):
        print("[GMAIL] persistent disk not present; stopped",flush=True)
        return
    activation=stamp(os.getenv("GMAIL_START_AFTER"))
    auth=[os.getenv("GMAIL_"+k,"").strip() for k in ("CLIENT_ID","CLIENT_SECRET","REFRESH_TOKEN")]
    mailbox=os.getenv("GMAIL_MAILBOX","").strip().lower()
    if not activation or not all(auth) or not re.fullmatch(r"[a-z0-9.]+@gmail\.com",mailbox):
        print("[GMAIL] authorization/activation config incomplete; stopped",flush=True)
        return
    state=root/"gmail_delivery_v1"
    state.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (state/"runner.lock").open("a") as guard:
        try:fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        now=datetime.now(timezone.utc)
        worker=Worker(root,Path("/var/data/stock-alert/vcp_b_line"),
                      Ledger(state/"delivery.sqlite3",now),Gmail(mailbox,mailbox,*auth),activation)
        while True:
            try:worker.poll(datetime.now(timezone.utc))
            except Exception as exc:
                print(f"[GMAIL] isolated poll failure ({type(exc).__name__})",flush=True)
            time.sleep(POLL)
