"""Read-only Render health evidence for the controlled Surface pilot."""
import base64, json, math, sqlite3, time, urllib.error
from datetime import datetime, date, time as clock, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, build_opener
from money_flow_mailbox_v1 import NoRedirect
from money_flow_surface_agent_v1 import dpapi, atomic_json

UTC=timezone.utc
from zoneinfo import ZoneInfo
TPE=ZoneInfo("Asia/Taipei")
WORKSPACE="tea-d7vfn6faqgkc7396kdq0"
SERVICE="srv-dasvnou0tbcc7399tl90"
ROOT=Path(__import__("os").environ["LOCALAPPDATA"])/"MoneyFlowResearch"/"controlled-pilot-20261221"
PROFILE=ROOT/"render-monitor.dpapi.json"
BAD=("[B FAIL CLOSED]","[B CLOCK FAIL CLOSED]","[B RECONCILE FAIL CLOSED]",
     "[SHARED WS ERROR]","[SHARED WS SERVER ERROR]","[BRIDGE FAIL CLOSED]",
     "HTTP Error 429","HTTP 429","Too Many Requests","[FUGLE 429 BACKOFF]","[MONEY FLOW] authentication locked")
_cache=None
_until=0

class WorkerHealthUnavailable(ValueError):
 def __init__(self,reason):
  super().__init__("worker_health_unverified")
  self.reason=reason

class WorkerHealthUnsafe(ValueError):
 def __init__(self,reason):
  super().__init__("worker_health_unsafe")
  self.reason=reason

def request(key,path,params):
 if path not in ("/v1/metrics/instance-count","/v1/logs"):
  raise ValueError("worker_health_unverified")
 req=Request("https://api.render.com"+path+"?"+urlencode(params,doseq=True),
             headers={"Authorization":"Bearer "+key,"Accept":"application/json"})
 try:
  with build_opener(NoRedirect()).open(req,timeout=8) as res:
   raw=res.read(1000001)
   if res.status!=200 or len(raw)>1000000:raise ValueError()
   return json.loads(raw)
 except urllib.error.HTTPError as exc:
  if exc.code in (401,403,429):raise WorkerHealthUnsafe("monitor_http_"+str(exc.code)) from None
  raise WorkerHealthUnavailable("monitor_request_failed") from None
 except Exception:
  raise WorkerHealthUnavailable("monitor_request_failed") from None

def key_load():
 try:
  if PROFILE.is_symlink() or PROFILE.stat().st_size>100000:raise ValueError()
  obj=json.loads(PROFILE.read_text(encoding="utf-8"))
  return dpapi(base64.b64decode(obj["protected"],validate=True),decrypt=True).decode()
 except Exception:
  raise WorkerHealthUnsafe("monitor_credential_unavailable") from None

def render_probe(key,now):
 end=now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
 start=(now.astimezone(UTC)-timedelta(seconds=180)).strftime("%Y-%m-%dT%H:%M:%SZ")
 metrics=request(key,"/v1/metrics/instance-count",
  {"resource":SERVICE,"startTime":start,"endTime":end,"resolutionSeconds":30})
 try:
  if not isinstance(metrics,list):raise ValueError()
  values=[]
  for series in metrics:
   labels={x["field"]:x["value"] for x in series.get("labels",[])}
   if labels.get("resource")==SERVICE:values.extend(series.get("values",[]))
  if not values:raise ValueError()
  latest=max(values,key=lambda v:datetime.fromisoformat(v["timestamp"]))
  age=(now-datetime.fromisoformat(latest["timestamp"])).total_seconds()
  if not 0<=age<=120 or type(latest["value"]) not in (int,float) or not math.isfinite(latest["value"]):raise ValueError()
 except (ValueError,KeyError,TypeError):
  raise WorkerHealthUnavailable("metrics_unverified") from None
 if latest["value"]<1:raise WorkerHealthUnsafe("worker_instance_unhealthy")
 logs=request(key,"/v1/logs",{"ownerId":WORKSPACE,"resource":SERVICE,
   "startTime":start,"endTime":end,"direction":"backward","limit":1,"text":list(BAD)})
 if not isinstance(logs,dict) or not isinstance(logs.get("logs"),list):
  raise WorkerHealthUnavailable("logs_unverified")
 if logs["logs"] or logs.get("hasMore"):
  text=json.dumps(logs["logs"]).lower()
  local=now.astimezone(TPE)
  if (9*60<=local.hour*60+local.minute<13*60+33 and any(x in text for x in ("http error 429","http 429","too many requests","[fugle 429 backoff]"))):
   raise WorkerHealthUnsafe("production_intraday_429")
  raise WorkerHealthUnsafe("worker_error_log")
 return {"instance_count":latest["value"],"metric_age_seconds":round(age,1),"error_matches":0}

def receipt_evidence(path,now):
 try:
  with __import__("contextlib").closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)) as db:
   rows=db.execute("""SELECT signal_at,published_at,received_at,context_json FROM events
     WHERE trade_day=? AND source='B' AND kind='signal' AND received_at>=? AND received_at<=?
     ORDER BY received_at DESC LIMIT 1001""",
     (now.astimezone(TPE).date().isoformat(),(now-timedelta(seconds=180)).isoformat(timespec="microseconds"),now.isoformat(timespec="microseconds"))).fetchall()
  if not rows:return {"receipts":0}
  if len(rows)>1000:raise ValueError()
  worst=0;timely=0;late=0
  for signal,published,received,raw in rows:
   ctx=json.loads(raw)
   if ctx.get("signal_class") not in ("A","B","C","P1"):raise ValueError()
   known=clock.fromisoformat(ctx["live_known_time"])
   day=now.astimezone(TPE).date()
   known_at=datetime.combine(day,known,tzinfo=TPE) if known.tzinfo is None else datetime.combine(day,known)
   s,p,r=map(datetime.fromisoformat,(signal,published,received))
   if not s<=known_at<=p<=r<=now:raise ValueError()
   discovery=(known_at-s).total_seconds()
   delivery=(p-known_at).total_seconds()
   relay=(r-p).total_seconds()
   # Existing 27 confirmed receipts had a maximum 89s known-to-publication delay.
   if delivery>90 or relay>180:raise ValueError()
   # B explicitly supports late discovery after recovery. Such a receipt
   # cannot establish timely recognition health for the switch.
   if discovery>60:late+=1
   else:timely+=1
   worst=max(worst,delivery)
  return {"receipts":timely,"late_discovery_receipts":late,
          "max_known_to_publication_seconds":round(worst,1)}
 except Exception:
  raise WorkerHealthUnsafe("receipt_evidence_invalid") from None

def health(path,*,fresh=False):
 global _cache,_until
 if not fresh and _cache is not None and time.monotonic()<_until:return _cache
 now=datetime.now(UTC)
 try:
  result={**render_probe(key_load(),now),**receipt_evidence(path,now)}
 except (WorkerHealthUnavailable,WorkerHealthUnsafe) as exc:
  _cache=None;_until=0
  from money_flow_pilot_v1 import log
  log("worker_health_failure",reason=exc.reason,hard=isinstance(exc,WorkerHealthUnsafe))
  raise
 except Exception:
  _cache=None;_until=0
  raise WorkerHealthUnavailable("health_check_error") from None
 from money_flow_pilot_v1 import log
 log("worker_health_verified",**result)
 _cache=result;_until=time.monotonic()+30
 return result

def confirm_recovery(check,safety,is_paused,save,sleep=time.sleep):
 """Only unavailable evidence can pause. Unsafe evidence always propagates."""
 paused=is_paused()
 successes=0
 while True:
  safety()
  try:
   evidence=check(fresh=paused)
  except WorkerHealthUnavailable as exc:
   paused=True;successes=0
   save("paused",exc.reason,successes)
   sleep(30)
   continue
  if not paused:return evidence
  successes+=1
  if successes>=3:
   safety()
   save("recovered","three_consecutive_checks",successes)
   return evidence
  save("paused","verifying",successes)
  sleep(30)

def setup():
 import tkinter as tk
 from tkinter import ttk
 root=tk.Tk();root.title("Surface Worker 唯讀監控設定")
 frame=ttk.Frame(root,padding=18);frame.pack(fill="both",expand=True)
 ttk.Label(frame,text="輸入 Render 工作區唯讀監控 API Key").pack(anchor="w")
 ttk.Label(frame,text="僅需 Monitoring Read 讀取權限。").pack(anchor="w",pady=5)
 entry=ttk.Entry(frame,show="*",width=48);entry.pack(fill="x",pady=8)
 status=ttk.Label(frame,text="");status.pack(anchor="w")
 def save():
  key=entry.get().strip()
  if not key:status.config(text="請輸入金鑰。");return
  try:
   metrics=request(key,"/v1/metrics/instance-count",{"resource":SERVICE,"resolutionSeconds":30})
   logs=request(key,"/v1/logs",{"ownerId":WORKSPACE,"resource":SERVICE,"limit":1})
   if not isinstance(metrics,list) or not isinstance(logs,dict) or not isinstance(logs.get("logs"),list):raise ValueError()
   ROOT.mkdir(parents=True,exist_ok=True)
   protected=base64.b64encode(dpapi(key.encode())).decode("ascii")
   if dpapi(base64.b64decode(protected),decrypt=True).decode()!=key:raise ValueError()
   atomic_json(PROFILE,{"protected":protected})
   entry.delete(0,"end")
   status.config(text="已安全儲存。可關閉視窗。")
  except Exception:
   status.config(text="驗證失敗。請核對工作區與 Logs、Metrics 讀取權限。")
 ttk.Button(frame,text="驗證並安全儲存",command=save).pack(anchor="w",pady=8)
 root.mainloop()

if __name__=="__main__":setup()

