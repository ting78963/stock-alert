"""Controlled 2026-12-21 transition. Uses existing collector and cloud projection."""
import json, os, sqlite3, time, urllib.error, shutil
import money_flow_quote_live_v3 as qlive
from datetime import datetime, timezone, timedelta, time as dtime
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, build_opener
import money_flow_pilot_v1 as p
from money_flow_surface_collect_v1 import FuglePages, SurfaceCollector, parse_page, project_minute
from money_flow_chart_cloud_v1 import projection, publish
from money_flow_surface_agent_v1 import load, mailbox_factory, atomic_json
from money_flow_mailbox_v1 import NoRedirect

DAY=p.DAY
ROOT=p.ROOT
RESEARCH=ROOT.parent/"research.sqlite"
HEALTH=ROOT.parent/"worker-health.json"
UTC=timezone.utc

def worker_health(*,fresh=False):
 from money_flow_render_health_v1 import health
 return health(RESEARCH,fresh=fresh)

def completeness(rows,observed,now):
 if not rows:return False,0
 total=0;minutes=set();last=None
 for r in rows:
  size=r.get("size");volume=r.get("volume");t=r.get("time")
  if type(size) is not int or size<=0 or type(volume) is not int or type(t) is not int:return False,0
  total+=size
  if volume!=total:return False,0
  last=datetime.fromtimestamp(t/1_000_000,UTC)
  minutes.add(last.astimezone(p.TPE).replace(second=0,microsecond=0))
 if last is None or not 0<=(now-last).total_seconds()<=120:return False,0
 local=now.astimezone(p.TPE)
 start=local.replace(hour=9,minute=0,second=0,microsecond=0)
 closed=max(0,int((local-start).total_seconds()//60))
 covered=sum(start<=m<start+timedelta(minutes=closed) for m in minutes)
 return closed>0 and covered==closed, covered/closed if closed else 0

class Stage:
 def __init__(self):
  ROOT.mkdir(parents=True,exist_ok=True)
  self.db=sqlite3.connect(ROOT/"stage-control.sqlite",isolation_level=None)
  self.db.execute("PRAGMA synchronous=FULL")
  self.db.executescript("""
  CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY,phase INTEGER,endpoint TEXT,symbol TEXT,state TEXT,at TEXT,rows INTEGER);
  CREATE TABLE IF NOT EXISTS lots(symbol TEXT PRIMARY KEY,lot INTEGER NOT NULL);
  CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY,v TEXT NOT NULL);
  CREATE TABLE IF NOT EXISTS pilot_rows(offset INTEGER PRIMARY KEY,observed TEXT,rows TEXT);
  CREATE TABLE IF NOT EXISTS raw_responses(call_id INTEGER PRIMARY KEY, observed TEXT NOT NULL, endpoint TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT NOT NULL);
  """)
  self.phase=1
  self.pending=None
  self.provider=FuglePages(ROOT/"pilot-policy.json",(ROOT/"surface-budget.sqlite").resolve(),
      p.key_load(),policy_loader=p.policy_loader,before_send=self.before_send)
  used=self.provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
  count,open_count=self.db.execute("SELECT count(*),sum(state='started') FROM calls").fetchone()
  if used!=count or open_count:raise ValueError("ambiguous_prior_request")
  self.collector=SurfaceCollector(RESEARCH)
  from money_flow_backfill_v1 import Backfill
  self.backfill=Backfill(self.collector,self.db,DAY)
  self.backfill.sync_live()
  self.db.execute("""CREATE TABLE IF NOT EXISTS backfill_page_offsets(
    day TEXT,symbol TEXT,offset INTEGER,call_id INTEGER,PRIMARY KEY(day,symbol,offset))""")
  self.last_health=0
  self.last_symbol=None
  self.prefer_trade=False
 def state(self,k):
  r=self.db.execute("SELECT v FROM state WHERE k=?",(k,)).fetchone()
  return r[0] if r else None
 def setstate(self,k,v):
  self.db.execute("INSERT OR REPLACE INTO state VALUES(?,?)",(k,str(v)))
 def local_safety(self,*,quote=False):
  if (ROOT/"pilot.stop").exists():raise ValueError("stop_latched")
  if p.POLICY.get("policy_type")=="owner_approved_daily_v2":
   now=datetime.now(p.TPE)
   limit=dtime(13,38) if quote and (p.POLICY.get("quote_close_grace") is True or p.POLICY.get("trade_backfill_close_grace") is True) else dtime(13,30)
   if now.date().isoformat()!=DAY or not dtime(9)<=now.time()<limit:raise ValueError("outside_authorized_session")
   p.policy_loader(ROOT/"pilot-policy.json",time.time())
  if time.monotonic()-self.last_health>10:
   p.health(require_relay=self.phase!=2);self.last_health=time.monotonic()
 def worker_health_recover(self,*,quote=False):
  from money_flow_render_health_v1 import confirm_recovery
  marker=ROOT/"worker-health.pause.json"
  def safety():
   self.local_safety(quote=quote)
   used,blocked=self.provider.budget.db.execute("SELECT used,blocked_until FROM budget WHERE id=1").fetchone()
   count,started=self.db.execute("SELECT count(*),sum(state='started') FROM calls").fetchone()
   if used!=count or started or blocked>time.time():raise ValueError("budget_unavailable")
  def paused():
   if not marker.exists():return False
   obj=json.loads(marker.read_text(encoding="utf-8"))
   if obj.get("status") not in ("paused","recovered"):raise ValueError("invalid_health_pause")
   return obj["status"]=="paused"
  def save(status,reason,successes):
   atomic_json(marker,{"status":status,"reason":reason,"consecutive_successes":successes,
                       "at":datetime.now(UTC).isoformat()})
   p.log("worker_health_pause" if status=="paused" else "worker_health_recovered",
         reason=reason,consecutive_successes=successes)
  return confirm_recovery(worker_health,safety,paused,save)
 def guard(self,*,quote=False):
  self.local_safety(quote=quote)
  if self.phase==2:self.worker_health_recover(quote=quote)
  self.local_safety(quote=quote)
 def before_send(self):
  if not self.pending:raise ValueError("missing_request_context")
  n=self.provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
  endpoint,symbol=self.pending
  self.db.execute("INSERT INTO calls VALUES(?,?,?,?,?,?,NULL)",(n,self.phase,endpoint,symbol,"started",datetime.now(UTC).isoformat()))
  p.log("attempt",phase=self.phase,endpoint=endpoint,symbol=symbol,sequence=n)
 def save_raw(self,endpoint,symbol,payload,observed):
  n=self.provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
  self.db.execute("INSERT INTO raw_responses VALUES(?,?,?,?,?)",(n,observed.isoformat(),endpoint,symbol,json.dumps(payload,separators=(",",":"),ensure_ascii=False)))
 def finished(self,nrows):
  n=self.provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
  self.db.execute("UPDATE calls SET state='ok',rows=? WHERE id=? AND state='started'",(nrows,n))
  p.log("response",phase=self.phase,sequence=n,rows=nrows)
 def wait_budget(self):
  row=self.provider.budget.db.execute("SELECT next_at,blocked_until,used FROM budget WHERE id=1").fetchone()
  if self.phase==1 and row[2]>=30:return False
  if p.POLICY.get("policy_type")=="owner_approved_daily_v2" and row[2]>=p.POLICY["total_research_requests"]:return False
  wait=max(row[0],row[1])-time.time()
  if wait>0:time.sleep(min(wait,30));return self.wait_budget()
  return True
 def lot(self,symbol):
  r=self.db.execute("SELECT lot FROM lots WHERE symbol=?",(symbol,)).fetchone()
  if r:return r[0]
  if not self.wait_budget():return None
  self.guard()
  status,_=self.provider.budget.reserve(time.time())
  if status!="reserved":raise ValueError("budget_unavailable")
  self.pending=("stock/intraday/ticker",symbol);self.before_send()
  req=Request("https://api.fugle.tw/marketdata/v1.0/stock/intraday/ticker/"+symbol,
      headers={"X-API-KEY":self.provider.key,"Accept":"application/json"})
  try:
   with build_opener(NoRedirect()).open(req,timeout=12) as res:
    raw=res.read(65537)
    if len(raw)>65536:raise ValueError("ticker_oversized")
    data=json.loads(raw)
    self.save_raw("stock/intraday/ticker",symbol,data,datetime.now(UTC))
  except urllib.error.HTTPError as exc:
   if exc.code==429:
    if hasattr(self.provider.budget,"on_429"):self.provider.budget.on_429(exc.headers.get("Retry-After"))
    else:self.provider.budget.backoff(time.time())
   raise ValueError("provider_http_"+str(exc.code)) from None
  except OSError:
   raise ValueError("provider_transport_error") from None
  lot=data.get("boardLot")
  if (data.get("symbol")!=symbol or data.get("date")!=DAY or data.get("securityStatus")!="NORMAL"
      or type(lot) is not int or not 1<=lot<=100000):
   raise ValueError("ticker_invalid")
  self.db.execute("INSERT INTO lots VALUES(?,?)",(symbol,lot));self.finished(1)
  return lot
 def fetch(self,symbol,day,offset):
  try:return self._fetch(symbol,day,offset)
  except Exception as exc:
   known={"provider_http_429","provider_http_401","provider_http_403","worker_health_unverified","worker_health_unsafe",
          "site_health_unverified","volume_cursor_mismatch","volume_mismatch","stop_latched",
          "relay_unhealthy","web_unhealthy","ticker_invalid"}
   p.stop(str(exc) if str(exc) in known else "collection_or_health_error")
   raise
 def _fetch(self,symbol,day,offset):
  if day!=DAY or not symbol.isalnum() or not 4<=len(symbol)<=8:raise ValueError("invalid_symbol")
  if self.phase==1 and symbol!="2330":raise ValueError("pilot_symbol")
  self.last_symbol=symbol
  unit=self.lot(symbol)
  if unit is None or not self.wait_budget():return None
  self.guard();self.pending=("stock/intraday/trades",symbol)
  page=self.provider.fetch(symbol,day,offset)
  if page is None:raise ValueError("budget_unavailable")
  self.save_raw("stock/intraday/trades",symbol,page[0],page[1])
  self.last_rows=len(page[0])
  if self.phase==2:
   previous=self.state("volume:"+symbol)
   prior=json.loads(previous) if previous else {"offset":0,"volume":0}
   if prior["offset"]!=offset:raise ValueError("volume_cursor_mismatch")
   total=prior["volume"]
   for r in page[0]:
    size=r.get("size");volume=r.get("volume")
    if type(size) is not int or size<=0 or type(volume) is not int or volume!=total+size:
     raise ValueError("volume_mismatch")
    total=volume
   self.pending_volume=(symbol,{"offset":offset+len(page[0]),"volume":total})
  return page[0],page[1],unit
 def pilot_step(self):
  if not self.wait_budget():return False
  row=self.db.execute("SELECT offset,rows FROM pilot_rows ORDER BY offset DESC LIMIT 1").fetchone()
  offset=0 if row is None else row[0]+len(json.loads(row[1]))
  page=self.fetch("2330",DAY,offset)
  if page is None:return False
  rows,observed,unit=page
  seen=set();last=None
  for raw,obs in self.db.execute("SELECT rows,observed FROM pilot_rows ORDER BY offset"):
   last=p.validate_rows(json.loads(raw),datetime.fromisoformat(obs),seen,last)
  p.validate_rows(rows,observed,seen,last)
  self.save_page("2330",rows,observed,unit,offset,last)
  if rows:self.db.execute("INSERT INTO pilot_rows VALUES(?,?,?)",(offset,observed.isoformat(),json.dumps(rows,separators=(",",":"))))
  self.finished(len(rows))
  return True
 def save_page(self,symbol,rows,observed,unit,offset,last):
  trades=parse_page(symbol,DAY,rows,observed,unit)
  ts=[int(t.traded_at.timestamp()*1_000_000) for t in trades]
  if ts and (ts!=sorted(ts) or (last is not None and ts[0]<last)):raise ValueError("page_order")
  if len({t.serial for t in trades})!=len(trades):raise ValueError("duplicate_serial")
  self.collector.store.save_many(trades)
  for minute in sorted({t.traded_at.astimezone(p.TPE).replace(second=0,microsecond=0) for t in trades}):
   project_minute(self.collector.pipeline.db,symbol,minute,observed)
  self.collector.pipeline.db.execute("""INSERT INTO surface_flow_cursor
    (day,symbol,offset,last_attempt,last_market_us,status) VALUES(?,?,?,?,?,?)
    ON CONFLICT(day,symbol) DO UPDATE SET offset=excluded.offset,last_attempt=excluded.last_attempt,
    last_market_us=excluded.last_market_us,status=excluded.status""",
    (DAY,symbol,offset+len(rows),observed.isoformat(),ts[-1] if ts else last,"page_saved" if rows else "awaiting_new_trades"))
 def cloud_check(self,symbol):
  cutoff=datetime.now(UTC)
  row=projection(RESEARCH,symbol,DAY,cutoff)
  if not row or not row["series"].get("observed_series"):raise ValueError("projection_empty")
  cfg,pw=load(ROOT.parent);mb=mailbox_factory(cfg,pw)()
  publish(mb,row)
  t=mb.call
  url=t.url.rsplit("/",1)[0]+"/money_flow_chart_projection_v1?"+urlencode({
   "select":"trade_day,symbol,observed_at,series","trade_day":"eq."+DAY,"symbol":"eq."+symbol,"limit":"1"})
  req=Request(url,headers={"apikey":t.key,"Authorization":"Bearer "+t.token(),"Accept":"application/json"})
  with build_opener(NoRedirect()).open(req,timeout=8) as res:
   raw=res.read(500001)
   if res.status!=200 or len(raw)>500000:raise ValueError("cloud_readback")
   data=json.loads(raw)
  if len(data)!=1:raise ValueError("cloud_readback")
  actual=data[0]
  try:
   current=datetime.now(UTC)
   actual_at=datetime.fromisoformat(actual["observed_at"])
   # The independent chart publisher can write a newer projection between
   # our publish and readback. Verify it against the same local cutoff.
   if not cutoff<=actual_at<=current:raise ValueError()
   expected=row if actual_at==cutoff else projection(RESEARCH,symbol,DAY,actual_at)
   known=[datetime.fromisoformat(x["known_at"]) for x in actual["series"]["observed_series"] if x.get("known_at")]
   if (actual.get("trade_day")!=DAY or actual.get("symbol")!=symbol
       or not 0<=(current-actual_at).total_seconds()<=120 or not expected
       or actual.get("series")!=expected["series"] or not known
       or not 0<=(actual_at-max(known)).total_seconds()<=120):raise ValueError()
  except (ValueError,KeyError,TypeError):raise ValueError("cloud_readback") from None
  return True
 def gate(self):
  if not self.state("pilot_validated"):
   calls=self.db.execute("SELECT count(*) FROM calls WHERE phase=1 AND state='ok'").fetchone()[0]
   if calls!=30:raise ValueError("pilot_count")
   rows=[]
   for (raw,) in self.db.execute("SELECT rows FROM pilot_rows ORDER BY offset"):rows.extend(json.loads(raw))
   now=datetime.now(UTC)
   ok,ratio=completeness(rows,now,now)
   p.log("completeness",phase=1,minute_ratio=ratio,rows=len(rows),volume_reconciled=ok)
   if not ok:raise ValueError("completeness_unverified")
   self.setstate("volume:2330",json.dumps({"offset":len(rows),"volume":sum(r["size"] for r in rows)}))
   # Cloud publishing is independently owned; no cloud readback may block local collection.
   self.setstate("pilot_validated",now.isoformat())
  return self.wait_for_signal()
 def wait_for_signal(self):
  waiting=False
  while p.session_open(datetime.now(p.TPE)) and datetime.now(p.TPE).date().isoformat()==DAY:
   self.guard()
   evidence=self.worker_health_recover()
   if evidence.get("receipts",0)>0:
    if not self.state("phase2_gate"):
     self.setstate("phase2_gate",datetime.now(UTC).isoformat())
     p.log("phase2_gate_pass",receipts=evidence["receipts"])
    else:p.log("phase2_resume_verified",receipts=evidence["receipts"])
    return True
   if not waiting:p.log("waiting_for_recognition");waiting=True
   time.sleep(15)
  return False
 def quote_step(self,symbol):
  # Independent official quote request, same ledger/lease/budget as trade pages.
  if not self.wait_budget():return "budget_wait"
  self.guard(quote=True)
  if shutil.disk_usage(RESEARCH.parent).free<1024**3:raise ValueError("disk_guard")
  status,_=self.provider.budget.reserve(time.time())
  if status!="reserved":return "budget_wait"
  self.pending=("stock/intraday/quote",symbol);self.before_send()
  req=Request("https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/"+symbol,
       headers={"X-API-KEY":self.provider.key,"Accept":"application/json"})
  try:
   with build_opener(NoRedirect()).open(req,timeout=12) as res:
    raw=res.read(262145)
    if len(raw)>262144:raise ValueError("quote_oversized")
    body=json.loads(raw)
   observed=datetime.now(UTC)
   self.save_raw("stock/intraday/quote",symbol,body,observed)
   q=qlive.save(self.collector.pipeline.db,body,symbol,DAY,observed)
  except (urllib.error.HTTPError,OSError,ValueError,KeyError,TypeError,OverflowError) as exc:
   code=exc.code if isinstance(exc,urllib.error.HTTPError) else None
   n=self.provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
   self.db.execute("UPDATE calls SET state='failed' WHERE id=? AND state='started'",(n,))
   p.log("quote_unavailable",symbol=symbol,sequence=n,http=code)
   if code==429:
    if hasattr(self.provider.budget,"on_429"):self.provider.budget.on_429(exc.headers.get("Retry-After"))
    else:self.provider.budget.backoff(time.time())
   if code in (401,403,429):raise ValueError("provider_http_"+str(code)) from None
   if isinstance(exc,(ValueError,KeyError,TypeError,OverflowError)):raise ValueError("quote_integrity") from None
   return "quote_unavailable"
  self.finished(1)
  p.log("quote_saved",symbol=symbol,market_at=q["market_at"],closed=q["closed"])
  return "quote_saved"

 def backfill_page(self,symbol,offset,closed):
  self.guard(quote=closed)
  if closed and p.POLICY.get("trade_backfill_close_grace") is not True:
   raise ValueError("outside_authorized_session")
  if shutil.disk_usage(RESEARCH.parent).free<1024**3:raise ValueError("disk_guard")
  cached=self.db.execute("""SELECT r.payload,r.observed FROM backfill_page_offsets b
    JOIN raw_responses r ON r.call_id=b.call_id WHERE b.day=? AND b.symbol=? AND b.offset=?""",
    (DAY,symbol,offset)).fetchone()
  if cached:return json.loads(cached[0]),datetime.fromisoformat(cached[1])
  # Never wait for a token while live work may become due.
  nxt,blocked=self.provider.budget.db.execute("SELECT next_at,blocked_until FROM budget WHERE id=1").fetchone()
  if time.time()<max(nxt,blocked):return None
  self.pending=("stock/intraday/trades",symbol)
  page=self.provider.fetch(symbol,DAY,offset)
  if page is None:return None
  rows,observed,unit=page
  self.db.execute("BEGIN IMMEDIATE")
  try:
   self.save_raw("stock/intraday/trades",symbol,rows,observed)
   n=self.provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
   # Empty live tails must be checked again after close.
   if rows:self.db.execute("INSERT OR REPLACE INTO backfill_page_offsets VALUES(?,?,?,?)",(DAY,symbol,offset,n))
   self.finished(len(rows))
   self.db.commit()
  except BaseException:
   self.db.rollback()
   raise
  return rows,observed
 def backfill_step(self,*,closed=False):
  self.guard(quote=closed)
  db=self.collector.pipeline.db
  symbols=[r[0] for r in db.execute("""SELECT DISTINCT symbol FROM events
    WHERE trade_day=? AND kind='signal' AND source IN ('P1','A','B','C')
    AND received_at<=?""",(DAY,datetime.now(UTC).isoformat(timespec="microseconds")))]
  def lot(symbol):
   row=self.db.execute("SELECT lot FROM lots WHERE symbol=?",(symbol,)).fetchone()
   return row[0] if row else None
  result=self.backfill.step(symbols,lot,self.backfill_page,datetime.now(UTC),closed=closed)
  if result=="recovered":self.backfill.sync_live()
  if result!="idle":p.log("backfill_state",status=result,closed=closed)
  return result

 def final_quote_step(self):
  now=datetime.now(UTC)
  symbols=[r[0] for r in self.collector.pipeline.db.execute(
    """SELECT DISTINCT symbol FROM events WHERE trade_day=? AND kind='signal'
       AND source IN ('P1','A','B','C') AND received_at<=?""",(DAY,now.isoformat(timespec="microseconds")))]
  self.provider.budget.target_rpm=60 if len(symbols)>=20 else 30
  symbol=qlive.due(self.db,self.collector.pipeline.db,DAY,symbols,now,final=True)
  return self.quote_step(symbol) if symbol else "idle"

 def live_step(self):
  self.phase=2
  self.provider.budget.phase2=True
  self.guard()
  if not self.wait_budget():raise ValueError("budget_unavailable")
  # Promote a previously VCP-only job if a qualifying non-VCP receipt arrived.
  db=self.collector.pipeline.db
  from money_flow_signal_archive_v1 import stamp
  eligible=db.execute("""SELECT event_id,symbol,received_at FROM events
      WHERE trade_day=? AND kind='signal' AND source IN ('P1','A','B','C') AND received_at<=?
      ORDER BY received_at,event_id""",(DAY,stamp(datetime.now(UTC)))).fetchall()
  for event,symbol,available in eligible:
   db.execute("""INSERT INTO flow_jobs(day,symbol,event_id,available,state) VALUES(?,?,?,?,'pending')
    ON CONFLICT(day,symbol) DO UPDATE SET event_id=excluded.event_id,available=excluded.available
    WHERE flow_jobs.event_id IN (SELECT event_id FROM events WHERE source='VCP')""",
    (DAY,symbol,event,available))
  if p.POLICY.get("policy_type")=="owner_approved_daily_v2":
   self.provider.budget.target_rpm=60 if len({symbol for _,symbol,_ in eligible})>=20 else 30
  if p.POLICY.get("quote_close_grace") is True:
   if not self.prefer_trade:
    symbol=qlive.due(self.db,db,DAY,[symbol for _,symbol,_ in eligible],datetime.now(UTC))
    if symbol:
     self.prefer_trade=True
     result=self.quote_step(symbol);self.quality_metrics()
     return result
   self.prefer_trade=False
  before=self.provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
  result=self.collector.step(datetime.now(UTC),self)
  after=self.provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
  if result=="unknown":raise ValueError("collector_unknown")
  if result=="disk_guard":raise ValueError("disk_guard")
  if after>before:
   # A ticker may precede the trade page. Ticker is finished immediately.
   self.finished(self.last_rows)
   symbol,volume=self.pending_volume
   self.setstate("volume:"+symbol,json.dumps(volume))
  # Independent chart publisher discovers committed revisions from SQLite.
  # A cloud outage must never stop local observation or advance any cloud ACK.
  self.quality_metrics()
  if result=="idle":
   recovered=self.backfill_step()
   if recovered!="idle":result=recovered
  p.log("collector_state",phase=2,status=result)
  return result
 def quality_metrics(self,*,force=False):
  if not force and time.monotonic()-getattr(self,"last_metrics",0)<60:return
  self.last_metrics=time.monotonic()
  now=datetime.now(UTC);local=now.astimezone(p.TPE)
  start=local.replace(hour=9,minute=0,second=0,microsecond=0)
  elapsed=min(270,max(0,int((local-start).total_seconds()//60)))
  db=self.collector.pipeline.db
  for symbol,signal,received in db.execute("""SELECT symbol,MIN(signal_at),MIN(received_at) FROM events
     WHERE trade_day=? AND kind='signal' AND source IN ('P1','A','B','C') AND received_at<=? GROUP BY symbol""",(DAY,now.isoformat(timespec="microseconds"))):
   minutes=set()
   for minute,observed in db.execute("SELECT minute,MAX(observed) FROM surface_minute_provisional WHERE symbol=? GROUP BY minute",(symbol,)):
    m=datetime.fromisoformat(minute).astimezone(p.TPE)
    known=datetime.fromisoformat(observed).astimezone(p.TPE)
    if start<=m<start+timedelta(minutes=elapsed) and known>=m+timedelta(minutes=1):minutes.add(m)
   def window(value):
    at=datetime.fromisoformat(value).astimezone(p.TPE)
    floor=at.replace(second=0,microsecond=0)
    first=max(start,floor+(timedelta(minutes=1) if at>floor else timedelta(0)))
    end=min(start+timedelta(minutes=elapsed),start+timedelta(minutes=270))
    return sum(first<=m<end for m in minutes),max(0,int((end-first).total_seconds()//60))
   sig_seen,sig_total=window(signal);rec_seen,rec_total=window(received)
   p.log("daily_quality",symbol=symbol,observed_closed_minutes=len(minutes),elapsed_closed_minutes=elapsed,
         after_signal_observed=sig_seen,after_signal_expected=sig_total,after_receipt_observed=rec_seen,after_receipt_expected=rec_total,
         independent_complete=False)
 def close(self):
  self.collector.close();self.provider.close();self.db.close()

def run():
 if (ROOT/"pilot.stop").exists() or not (p.CREDENTIAL_ROOT/"collector.dpapi.json").is_file():return
 now=datetime.now(p.TPE)
 quote_grace=p.POLICY.get("quote_close_grace") is True
 backfill_grace=p.POLICY.get("trade_backfill_close_grace") is True
 if now.date().isoformat()!=DAY or now.time()>=(dtime(13,38) if quote_grace or backfill_grace else dtime(13,30)):return
 while datetime.now(p.TPE).time()<dtime(9):
  if datetime.now(p.TPE).date().isoformat()!=DAY:return
  time.sleep(15)
 s=None
 try:
  from money_flow_render_health_v1 import key_load
  key_load()  # Monitoring must be available before spending pilot requests.
  s=Stage()
  if p.POLICY.get("policy_type")=="owner_approved_daily_v2":
   # First controlled 2330 trial already passed on 12/21. Do not repeat it each day.
   s.phase=2;s.provider.budget.phase2=True;s.guard(quote=quote_grace)
   s.setstate("daily_gate",datetime.now(UTC).isoformat())
  elif s.state("phase2_gate"):
   if not s.wait_for_signal():return
   s.phase=2;s.provider.budget.phase2=True
  else:
   while s.pilot_step():pass
   if not s.gate():return
   s.phase=2;s.provider.budget.phase2=True
  while (p.session_open(datetime.now(p.TPE)) and datetime.now(p.TPE).date().isoformat()==DAY
         and datetime.now(p.TPE).time()<dtime(13,30)):
   result=s.live_step()
   if p.POLICY.get("policy_type")=="owner_approved_daily_v2":
    time.sleep(2 if result in ("idle","budget_wait") else 0.5)
   else:time.sleep(2 if result=="page_saved" else 15)
  # No trade/ticker requests after 13:30. Only final official quotes for
  # already-received eligible stocks, through 13:38, under same limits.
  while (quote_grace or backfill_grace) and datetime.now(p.TPE).date().isoformat()==DAY and dtime(13,30)<=datetime.now(p.TPE).time()<dtime(13,37,40):
   result=s.final_quote_step() if quote_grace else "idle"
   if result=="idle" and backfill_grace:result=s.backfill_step(closed=True)
   time.sleep(2 if result in ("idle","budget_wait") else 0.5)
 except Exception as exc:
  known={"worker_health_unverified","worker_health_unsafe","site_health_unverified","volume_cursor_mismatch","volume_mismatch","pilot_count","completeness_unverified","cloud_readback","projection_empty",
   "stop_latched","collector_unknown","provider_http_429","provider_http_401","provider_http_403","relay_unhealthy","web_unhealthy","disk_guard","outside_authorized_session","budget_unavailable"}
  reason=str(exc) if str(exc) in known else "stage_or_health_unverified"
  p.stop(reason)
 finally:
  if s:
   try:s.quality_metrics(force=True)
   except Exception:p.log("daily_quality_unavailable")
   finally:s.close()
  p.log("stage_run_end")

