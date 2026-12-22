"""One-day, raw-only Surface pilot approved in issue #96."""
import argparse, base64, getpass, json, os, sqlite3, subprocess, sys, time, warnings
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import build_opener, HTTPRedirectHandler, Request
from zoneinfo import ZoneInfo
from money_flow_surface_agent_v1 import dpapi, atomic_json
from money_flow_surface_collect_v1 import FuglePages, session_open

TPE=ZoneInfo("Asia/Taipei")
DAY="2026-12-21"
ROOT=Path(os.environ["LOCALAPPDATA"])/"MoneyFlowResearch"/"controlled-pilot-20261221"
CREDENTIAL_ROOT=ROOT
POLICY={
 "policy_type":"owner_approved_pilot_v1",
 "reference":"https://github.com/ting78963/stock-alert/issues/96#issuecomment-7889696711",
 "account_rpm":600,"surface_ceiling_rpm":180,"production_reserve_rpm":420,
 "risk_acceptance":"Shared 600 assumed; observed 99 is a lower bound; full account peak unknown.",
 "total_research_requests":30,"allowed_trading_dates":["2026-12-21"],
 "symbols":["2330"],"expires_at":"2026-12-21T13:30:00+08:00",
 "data_mode":"raw_unverified_units"
}
def log(event,**fields):
 ROOT.mkdir(parents=True,exist_ok=True)
 with (ROOT/f"usage-{DAY}.jsonl").open("a",encoding="utf-8") as f:
  f.write(json.dumps({"at":datetime.now(timezone.utc).isoformat(),"event":event,**fields},ensure_ascii=True)+"\n")
  f.flush();os.fsync(f.fileno())
def stop(reason):
 if (ROOT/"pilot.stop").exists():return
 try:
  atomic_json(ROOT/"pilot.stop",{"at":datetime.now(timezone.utc).isoformat(),"reason":reason})
 finally: log("paused",reason=reason)
def policy_loader(path,now):
 p=json.loads(Path(path).read_text(encoding="utf-8"))
 if p!=POLICY or now>=datetime.fromisoformat(POLICY["expires_at"]).timestamp():
  raise ValueError("policy_invalid_or_expired")
 return p
class NoRedirect(HTTPRedirectHandler):
 def redirect_request(self,*args,**kwargs):return None
def health(*,require_relay=True,relay_root=None):
 if (ROOT/"pilot.stop").exists():raise ValueError("stop_latched")
 try:
  s=json.loads(((relay_root or ROOT.parent)/"relay.status.json").read_text(encoding="utf-8"))
  age=(datetime.now(timezone.utc)-datetime.fromisoformat(s["updated_at"])).total_seconds()
  if s.get("state")!="HEALTHY" or not 0<=age<=180:raise ValueError("relay_unhealthy")
 except (OSError,ValueError,KeyError,TypeError):
  if require_relay:raise ValueError("relay_unhealthy") from None
  log("relay_degraded_existing_jobs_only")
 req=Request("https://stock-alert-91j1.onrender.com/status",headers={"Accept":"application/json"})
 with build_opener(NoRedirect()).open(req,timeout=8) as r:
  raw=r.read(65537)
  if r.status!=200 or len(raw)>65536:raise ValueError("web_unhealthy")
  data=json.loads(raw)
 if data.get("status")!="ok" or data.get("fugle_key_configured") is not True:
  raise ValueError("web_unhealthy")
def configure():
 ROOT.mkdir(parents=True,exist_ok=True)
 with warnings.catch_warnings():
  warnings.simplefilter("error",getpass.GetPassWarning)
  key=getpass.getpass("Fugle API key (hidden): ").strip()
 if not key:raise ValueError("empty_key")
 enc=base64.b64encode(dpapi(key.encode())).decode("ascii")
 if dpapi(base64.b64decode(enc),decrypt=True).decode()!=key:raise ValueError("dpapi_check_failed")
 atomic_json(ROOT/"collector.dpapi.json",{"protected":enc})
 atomic_json(ROOT/"pilot-policy.json",POLICY)
 log("configured",policy=POLICY["policy_type"])
 print("DPAPI_CONFIGURED",flush=True)
def key_load():
 cfg=json.loads((CREDENTIAL_ROOT/"collector.dpapi.json").read_text(encoding="utf-8"))
 return dpapi(base64.b64decode(cfg["protected"],validate=True),decrypt=True).decode()
def validate_rows(rows,observed,seen,last):
 from decimal import Decimal
 for r in rows:
  serial=str(r["serial"])
  t=int(r["time"])
  price=Decimal(str(r["price"]));size=Decimal(str(r["size"]))
  at=datetime.fromtimestamp(t/1_000_000,timezone.utc)
  if (not serial.isdigit() or serial in seen or serial=="99999999"
      or at.astimezone(TPE).date().isoformat()!=DAY or at>observed
      or (last is not None and t<last) or not price.is_finite() or price<=0
      or not size.is_finite() or size<=0 or size!=size.to_integral_value()):
   raise ValueError("invalid_page")
  seen.add(serial);last=t
 return last
def run():
 ROOT.mkdir(parents=True,exist_ok=True)
 if (ROOT/"pilot.stop").exists():return
 if not (ROOT/"collector.dpapi.json").is_file():return
 now=datetime.now(TPE)
 if now.date().isoformat()!="2026-12-21" or now.hour>=14:return
 db=sqlite3.connect(ROOT/"pilot-raw.sqlite")
 db.execute("PRAGMA synchronous=FULL")
 db.execute("CREATE TABLE IF NOT EXISTS pages(day TEXT,symbol TEXT,offset INTEGER,observed TEXT,rows TEXT,PRIMARY KEY(day,symbol,offset))")
 db.commit()
 seen=set();last_time=None
 for (raw,observed) in db.execute("SELECT rows,observed FROM pages ORDER BY offset"):
  last_time=validate_rows(json.loads(raw),datetime.fromisoformat(observed),seen,last_time)
 provider=None
 try:
  def before_send():log("attempt",symbol="2330",endpoint="stock/intraday/trades")
  while True:
   now=datetime.now(TPE)
   if now.date().isoformat()!="2026-12-21" or now.hour>13 or (now.hour==13 and now.minute>=30):break
   if not session_open(now):
    time.sleep(15);continue
   health()
   if provider is None:
    provider=FuglePages(ROOT/"pilot-policy.json",(ROOT/"surface-budget.sqlite").resolve(),key_load(),
                        policy_loader=policy_loader,before_send=before_send)
   last=db.execute("SELECT offset,rows FROM pages WHERE day=? AND symbol=? ORDER BY offset DESC LIMIT 1",("2026-12-21","2330")).fetchone()
   offset=0 if last is None else last[0]+len(json.loads(last[1]))
   page=provider.fetch("2330","2026-12-21",offset)
   if page is None:
    used=provider.budget.db.execute("SELECT used FROM budget WHERE id=1").fetchone()[0]
    if used>=POLICY["total_research_requests"]:
     log("budget_exhausted",used=used);break
    time.sleep(30);continue
   rows,observed,_=page
   try:last_time=validate_rows(rows,observed,seen,last_time)
   except Exception:raise ValueError("invalid_page") from None
   if rows:
    db.execute("INSERT INTO pages VALUES (?,?,?,?,?)",("2026-12-21","2330",offset,observed.isoformat(),json.dumps(rows,separators=(",",":"))))
    db.commit()
   log("response",symbol="2330",offset=offset,rows=len(rows))
   time.sleep(30)
 except Exception as exc:
  code=str(exc)
  reason=code if code in ("provider_http_429","provider_http_401","provider_http_403","relay_unhealthy","web_unhealthy","stop_latched","invalid_page") else "collection_or_health_error"
  stop(reason)
 finally:
  if provider is not None:provider.close()
  db.close()
  log("run_end")
def main():
 p=argparse.ArgumentParser();p.add_argument("action",choices=["configure","run","check","stop"]);a=p.parse_args()
 if a.action=="configure":configure()
 elif a.action=="check":
  key_load();policy_loader(ROOT/"pilot-policy.json",time.time());print("CONFIG_CHECK_OK")
 elif a.action=="stop":stop("operator")
 else:
  if datetime.now(TPE).date().isoformat()>"2026-12-21":
   from money_flow_daily_pilot_v2 import run as daily_run
   daily_run()
  else:
   from money_flow_stage_v1 import run as staged_run
   staged_run()
if __name__=="__main__":
 try:main()
 except Exception:raise SystemExit("PILOT_FAILED") from None

