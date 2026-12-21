# -*- coding: utf-8 -*-
"""Trend production worker v2: A 5s -> in-process B runners -> ONE shared Fugle WS."""
from __future__ import annotations
import argparse,json,os,queue,runpy,sys,threading,time
from datetime import datetime
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from weakref import ref
from zoneinfo import ZoneInfo
from twse_session_gate_v1 import is_scheduled_open
from group_limit_up import monitor_loop as group_limit_up_monitor_loop
from shared_ws_subscriptions_v1 import CandleSubscriptions
from b_code_loader_v1 import load_b_code

BASE=Path(__file__).resolve().parent
A=BASE/"fugle_a_scanner_v2_4.py"; BR=BASE/"fugle_b_live_runner_v2_p1_final.py"
TPE=ZoneInfo("Asia/Taipei"); HOST="127.0.0.1"; PORT=int(os.environ.get("TREND_HANDOFF_PORT","8765"))
LINE_SEND=os.environ.get("TREND_LINE_SEND","0").strip().lower() in {"1","true","yes","on"}
# Independent intraday VCP notification only. Explicit opt-in restores sending.
VCP_BREAKOUT_LINE_ENABLED=os.environ.get("VCP_BREAKOUT_LINE_ENABLED","0").strip().lower() in {"1","true","yes","on"}
STATE_ROOT=Path(os.environ.get("PRODUCTION_STATE_DIR",str(BASE/"_production_output")))
_lock=threading.RLock(); _runners={}; _queues={}; _launching=set(); _ws_app=None; _ws_ready=False
_ws_epoch_app=None; _ws_subscriptions=CandleSubscriptions()
_ws_control_queue=queue.Queue(maxsize=4096)
_last_ws_minute={}; _last_ws_fingerprint={}; _last_overflow_log={}
_f14_done=set(); _f14_day=None; _f14_path=None

def now_tpe(): return datetime.now(TPE)

def _atomic_json(path,obj):
    tmp=path.with_suffix(path.suffix+".tmp")
    tmp.write_text(json.dumps(obj,ensure_ascii=False,sort_keys=True,indent=2),encoding="utf-8")
    tmp.replace(path)

def f14_bootstrap(day):
    global _f14_day,_f14_path
    day=str(day)[:10];root=STATE_ROOT/"f14_done";root.mkdir(parents=True,exist_ok=True)
    path=root/f"{day}.json";done=set()
    if path.exists():
        x=json.loads(path.read_text(encoding="utf-8"))
        if x.get("schema")!="f14_done_v1" or x.get("date")!=day:raise RuntimeError("F14 registry identity/schema mismatch")
        done={key(day,s) for s in x.get("stock_ids",[])}
    bday=STATE_ROOT/"b_live_runner_v2_p1"/day
    if bday.is_dir():
        for sd in bday.iterdir():
            if not sd.is_dir():continue
            sid=sd.name.zfill(4)
            for fn in ("signal_event.json","p1_signal_event.json"):
                ep=sd/fn
                if not ep.is_file():continue
                try:e=json.loads(ep.read_text(encoding="utf-8"))
                except Exception as ex:
                    raise RuntimeError(f"F14 authoritative event unreadable: {ep}: {ex!r}") from ex
                if e.get("date")==day and str(e.get("stock_id","")).zfill(4)==sid and e.get("line_sent") is True:
                    done.add(key(day,sid));break
    with _lock:
        _f14_done.clear();_f14_done.update(done);_f14_day=day;_f14_path=path
    _atomic_json(path,{"schema":"f14_done_v1","date":day,"stock_ids":sorted(x.split("|")[1] for x in done)})
    print(f"[F14 BOOTSTRAP] date={day} DONE={len(done)}",flush=True)

def f14_mark_done(k):
    with _lock:
        if _f14_day!=k.split("|",1)[0]:raise RuntimeError(f"F14 day mismatch loaded={_f14_day} key={k}")
        _f14_done.add(k)
        _atomic_json(_f14_path,{"schema":"f14_done_v1","date":_f14_day,"stock_ids":sorted(x.split("|")[1] for x in _f14_done)})
    print(f"[F14 DONE] {k}",flush=True)

def f14_ensure_day(day):
    day=str(day)[:10]
    with _lock:
        if _f14_day==day:return
        # Same lifecycle lock: exactly one rollover bootstrap; no half-switched DONE/CLAIM state.
        f14_bootstrap(day)

def retire_runner(k,r=None,reason="line",worker_exiting=False):
    sid=k.split("|",1)[1]
    with _lock:
        if r is not None and _runners.get(k) is not r: return
        if r is not None:r.retired=True
        q=_queues.pop(k,None);_runners.pop(k,None);_launching.discard(k)
        _last_ws_minute.pop(k,None);_last_ws_fingerprint.pop(k,None);_last_overflow_log.pop(k,None)
    if q is not None:
        with q.mutex:
            dropped=len(q.queue)
            q.queue.clear()
            q.unfinished_tasks-=dropped
            if q.unfinished_tasks<0:raise RuntimeError("B retirement queue accounting underflow")
            if not worker_exiting:
                q.queue.append(None)
                q.unfinished_tasks+=1
                q.not_empty.notify()
    with _lock:
        if _ws_ready and not any(x.split("|",1)[1]==sid for x in _runners):
            _ws_subscriptions.forget(sid,time.monotonic(),_send_ws_control)
    print(f"[B RETIRE] {k} reason={reason}; stop requested",flush=True)
def key(day,sid): return f"{day}|{str(sid).zfill(4)}"
def ws_fingerprint(row): return (row["minute"],row["open"],row["high"],row["low"],row["close"],row["volume"])

def preflight():
    need=[A,BR,BASE/"fugle_b_engine_v2_p1.py",BASE/"fugle_b_data_adapter_v1.py",
          BASE/"run_strong_x_frozen_trend_live_auditor_v4.py",BASE/"audit_strong_4day_frozen_early_abc_buy_2026_v1.py",
          BASE/"backend/events/attack_engine.py",BASE/"line_signal_notifier_v2.py"]
    miss=[x.name for x in need if not x.is_file()]
    if miss: raise RuntimeError("missing production files: "+", ".join(miss))
    if not os.environ.get("FUGLE_API_KEY","").strip(): raise RuntimeError("FUGLE_API_KEY missing")
    if LINE_SEND and not (os.environ.get("LINE_TOKEN","").strip() or os.environ.get("LINE_CHANNEL_ACCESS_TOKEN","").strip()):
        raise RuntimeError("LINE token missing")
    if LINE_SEND and not (os.environ.get("GROUP_ID","").strip() or os.environ.get("LINE_TO_ID","").strip()):
        raise RuntimeError("LINE destination missing")

def runner_module(): return load_b_code(BR,"__shared_b_runner__")

def b_time_expired(now=None):
    n=now or now_tpe()
    return (n.hour,n.minute)>=(13,31)

def worker_loop(k,r,q):
    while True:
        item=q.get()
        try:
            if item is None:return
            with r.lock:
                if getattr(r,"retired",False) or b_time_expired():continue
                a,c,d=r.merge([item],"ws")
                if r.first_ws_candle is None:r.first_ws_candle=item["minute"]
                r.last_ws_candle=item["minute"]
                r.evaluate_completed("shared_websocket_completed_minute")
            with _lock:
                if k in _runners and not getattr(r,"retired",False):
                    _last_ws_minute[k]=item["minute"];_last_ws_fingerprint[k]=ws_fingerprint(item)
                elif getattr(r,"retired",False):continue
                else:return
        except BaseException as e:
            print(f"[B FAIL CLOSED] {k} {type(e).__name__}: {e}; runner disabled",flush=True)
            # Also retire the remote subscription on runner failure.
            retire_runner(k,r,reason="failure",worker_exiting=True)
            return
        finally:
            q.task_done()

def launch_vcp_flex(payload, dry_run=False):
    """Independent VCP notification: no ABC runner, shared WS or F14 claim."""
    from a_vcp_line_notify_v1 import notify_once
    sid=str(payload["stock_id"]).zfill(4)
    day=str(payload["date"])[:10]
    k=key(day,sid)
    vcp=payload.get("vcp")
    if not isinstance(vcp,dict):
        raise ValueError("VCP payload missing confirmed breakout data")
    event={
        "stock_id":sid, "name":str(payload.get("name") or sid),
        "stock_name":str(payload.get("name") or sid),
        "date":day, "recognition_time":str(vcp.get("recognition_time") or payload["discovered_at"]),
        "pivot":vcp.get("pivot"), "price":vcp.get("price"),
        "recognition_price":vcp.get("price"),
        "change_pct":payload.get("change_pct"), "vol_ratio":payload.get("vol_ratio"),
        "volume_zhang":vcp.get("volume_zhang"),
        "recognition_volume_zhang":vcp.get("volume_zhang"),
        "vcp":dict(vcp),
    }
    # Validate the actual breakout even if the caller supplies source=VCP.
    from a_vcp_flex_v1 import build_vcp_flex
    build_vcp_flex(event)
    if not float(event["price"])>float(event["pivot"]):
        raise ValueError("VCP price has not broken pivot")
    if dry_run:
        return {"ok":True,"key":k,"launched":True,"dry_run":True}
    # Persist VCP receipts on the Render disk; preserve isolated-test state roots.
    vcp_root = (Path("/var/data/stock-alert/vcp_b_line")
                if Path("/var/data").is_dir()
                else STATE_ROOT/"vcp_b_line")
    path=vcp_root/f"{day}.json"
    with _lock:
        path.parent.mkdir(parents=True,exist_ok=True)
        sent=json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if k in sent:
            return {"ok":True,"key":k,"duplicate":True,"launched":False}
        # A successful silent observation is NOT a LINE receipt. Keep it separate
        # from vcp_b_line so F15/relay and existing delivery audits stay truthful.
        suppressed_path=vcp_root.parent/"vcp_breakout_suppressed"/f"{day}.json"
        suppressed=json.loads(suppressed_path.read_text(encoding="utf-8")) if suppressed_path.exists() else {}
        if k in suppressed:
            return {"ok":True,"key":k,"duplicate":True,"launched":False,
                    "vcp_flex_sent":False,"vcp_notification_suppressed":True}
        if not VCP_BREAKOUT_LINE_ENABLED:
            suppressed[k]={"schema":"vcp_breakout_observation_v1", **event,
                           "signal_class":"VCP","line_sent":False,
                           "notification_status":"suppressed",
                           "line_success_time_known":False,
                           "observed_at_taipei":now_tpe().isoformat(timespec="seconds")}
            suppressed_path.parent.mkdir(parents=True,exist_ok=True)
            _atomic_json(suppressed_path,suppressed)
            print(f"[B VCP FLEX SUPPRESSED] {k}",flush=True)
            # ACK the existing A handoff, without consuming B/F14 eligibility.
            return {"ok":True,"key":k,"launched":True,
                    "vcp_flex_sent":False,"vcp_notification_suppressed":True}
        if not LINE_SEND:
            raise RuntimeError("VCP LINE sending disabled; retry when enabled")
        # notify_once uses LINE's deterministic retry key for uncertain responses.
        if not notify_once(event,sent):
            raise RuntimeError("VCP notification not sent")
        sent[k]={"schema":"vcp_signal_event_v1", **event,
                 "signal_class":"VCP", "line_sent":True,
                 "line_success_at_taipei":now_tpe().isoformat(timespec="seconds"),
                 "line_success_time_known":True}
        _atomic_json(path,sent)
    print(f"[B VCP FLEX SENT] {k}",flush=True)
    return {"ok":True,"key":k,"launched":True,"vcp_flex_sent":True}

def launch_b(payload,dry_run=False):
    for x in ("stock_id","date","discovered_at"):
        if not payload.get(x): raise ValueError("missing: "+x)
    sid=str(payload["stock_id"]).zfill(4); day=str(payload["date"])[:10]; disc=str(payload["discovered_at"]); stock_name=str(payload.get("name") or payload.get("stock_name") or "").strip(); k=key(day,sid)
    if str(payload.get("source") or "").upper()=="VCP":
        return launch_vcp_flex(payload,dry_run)
    f14_ensure_day(day)
    with _lock:
        if not dry_run and b_time_expired():
            return {"ok":True,"session_closed":True,"launched":False,"key":k}
        if k in _f14_done:
            print(f"[F14 SKIP DONE] {k} before Runner construction",flush=True)
            return {"ok":True,"already_done":True,"launched":False,"key":k}
        if k in _runners or k in _launching:
            return {"ok":True,"duplicate":True,"launched":False,"key":k}
        if not dry_run:
            _launching.add(k)
    if dry_run:return {"ok":True,"duplicate":False,"launched":False,"dry_run":True,"key":k}
    try:
        M=runner_module(); R=M["Runner"]
        runner_ref=None
        def on_line_sent(path,label,event):
            owner=runner_ref() if runner_ref is not None else None
            if owner is None:return
            f14_mark_done(k);retire_runner(k,owner)
            if LINE_SEND and not dry_run and os.getenv('AI_MARKET_TOPIC_ENABLED','0')=='1':
                try:
                    from ai_market_topic.external_dispatch import submit
                    submit(event,stock_name)
                except Exception as exc:
                    print('[AI TOPIC] isolated handoff failure:',type(exc).__name__,flush=True)
        r=R(sid,day,disc,0,line_send=LINE_SEND,stock_name=stock_name,recognition_source=str(payload.get("source") or "").strip(),on_line_sent=on_line_sent)
        runner_ref=ref(r)
        r.rest_reconcile("startup")
        if getattr(r,"retired",False):
            with _lock:_launching.discard(k)
            return {"ok":True,"already_done":True,"launched":False,"key":k,"line_completed_during_startup":True}
        q=queue.Queue(maxsize=2000)
        with _lock:
            if b_time_expired():
                _launching.discard(k)
                return {"ok":True,"session_closed":True,"launched":False,"key":k}
            _runners[k]=r;_queues[k]=q;_launching.discard(k)
        threading.Thread(target=worker_loop,args=(k,r,q),daemon=True).start()
        subscribe_symbol(sid)
        print(f"[B START] {k} shared-WS LINE={'ON' if LINE_SEND else 'DRY'}",flush=True)
        return {"ok":True,"duplicate":False,"launched":True,"key":k,"shared_ws":True}
    except BaseException:
        with _lock:_launching.discard(k)
        raise

def _send_ws_control(event,data):
    if not _ws_ready or _ws_app is None or _ws_epoch_app is not _ws_app:
        return
    packet={"event":event}
    if data is not None:packet["data"]=data
    state=_ws_subscriptions
    if event=="subscribe":
        symbol=data["symbol"]; ticket=(symbol,state.starting[symbol])
    elif event=="unsubscribe":
        matches=[(key,stamp) for key,stamp in state.stopping.items() if key[1]==data["id"]]
        if len(matches)!=1:return
        ticket=matches[0]
    else:
        ticket=state.probe
    try:
        _ws_control_queue.put_nowait((_ws_app,packet,ticket))
    except queue.Full:
        print(f"[SHARED WS CONTROL QUEUE FULL] {event}; pending",flush=True)


def drain_ws_control_once(block=False):
    """Transmit outside both lifecycle and Runner locks; False if idle."""
    try:app,packet,ticket=_ws_control_queue.get(block=block)
    except queue.Empty:return False
    try:
        with _lock:
            state=_ws_subscriptions
            current=_ws_ready and app is _ws_app and app is _ws_epoch_app
            if current:
                event=packet["event"]
                if event=="subscribe":
                    current=state.starting.get(ticket[0])==ticket[1]
                elif event=="unsubscribe":
                    current=state.stopping.get(ticket[0])==ticket[1]
                else:
                    current=state.probe is ticket
        if current:
            try:app.send(json.dumps(packet))
            except Exception as exc:
                print(f"[SHARED WS CONTROL SEND] {packet['event']} {type(exc).__name__}; pending",flush=True)
    finally:_ws_control_queue.task_done()
    return True


def ws_control_loop():
    while True:drain_ws_control_once(block=True)


def subscribe_symbol(sid):
    with _lock:
        if (_ws_ready and _ws_epoch_app is _ws_app
                and any(k.split("|",1)[1]==sid for k in _runners)):
            _ws_subscriptions.want(sid,time.monotonic(),_send_ws_control)


def maintain_ws_subscriptions(now=None):
    with _lock:
        if _ws_ready and _ws_epoch_app is _ws_app:
            _ws_subscriptions.maintain(time.monotonic() if now is None else now,_send_ws_control)


def route_message(msg,ws=None):
    global _ws_ready,_ws_epoch_app
    with _lock:
        if ws is not None and ws is not _ws_app:return
    try:o=json.loads(msg)
    except:return
    ev=str(o.get("event","")) if isinstance(o,dict) else ""
    if ev in ("error","server_error"):
        print("[SHARED WS SERVER ERROR] "+str(o)[:300],flush=True);return
    if ev=="authenticated":
        with _lock:
            if _ws_app is None or (ws is not None and ws is not _ws_app):return
            if _ws_ready and _ws_epoch_app is _ws_app:return
            _ws_epoch_app=_ws_app;_ws_ready=True;_ws_subscriptions.reset()
            syms=sorted({k.split("|")[1] for k in _runners})
            for sid in syms:subscribe_symbol(sid)
        print(f"[SHARED WS] authenticated; subscriptions={len(syms)}",flush=True);return
    if ev in ("subscribed","unsubscribed","subscriptions"):
        with _lock:
            if _ws_ready and _ws_epoch_app is _ws_app and (ws is None or ws is _ws_app):
                _ws_subscriptions.receive(ev,o.get("data"),time.monotonic(),_send_ws_control)
        return
    stack=[o]
    while stack:
        x=stack.pop()
        if isinstance(x,list):stack.extend(x);continue
        if not isinstance(x,dict):continue
        for z in ("data","candle","candles"):
            if z in x:stack.append(x[z])
        sid=str(x.get("symbol") or x.get("code") or "")
        if not sid or not all(z in x for z in ("open","high","low","close","volume")):continue
        raw=x.get("date") or x.get("time") or x.get("timestamp")
        if raw is None:continue
        try:
            import pandas as pd
            if isinstance(raw,(int,float)):
                dt=pd.to_datetime(raw,unit="ms" if raw>10**11 else "s",utc=True).tz_convert("Asia/Taipei")
            else:
                dt=pd.to_datetime(raw)
                if dt.tzinfo is not None:dt=dt.tz_convert("Asia/Taipei")
            day=dt.strftime("%Y-%m-%d"); minute=dt.strftime("%H:%M:00")
        except:return
        k=key(day,sid)
        with _lock:
            if b_time_expired():return
            q=_queues.get(k)
        if q is None:return
        row={"date":day,"stock_id":sid,"minute":minute,"open":x["open"],"high":x["high"],"low":x["low"],"close":x["close"],"volume":x["volume"]}
        # Coalesce repeated Fugle revisions of the same stock+minute. B consumes
        # completed-minute state; exact duplicates can be dropped, but a changed
        # same-minute OHLCV revision must reach Runner.merge() for reconciliation.
        with _lock:
            if (ws is not None and ws is not _ws_app) or _queues.get(k) is not q:return
            if _last_ws_minute.get(k)==minute and _last_ws_fingerprint.get(k)==ws_fingerprint(row):return
            with q.mutex:
                for i in range(len(q.queue)-1,-1,-1):
                    z=q.queue[i]
                    if isinstance(z,dict) and z.get("minute")==minute:
                        q.queue[i]=row
                        return
            try:q.put_nowait(row)
            except queue.Full:
                now=time.monotonic(); last=_last_overflow_log.get(k,0.0)
                if now-last>=5.0:
                    _last_overflow_log[k]=now
                    print(f"[B FAIL CLOSED] {k} queue overflow size={q.qsize()}; NO PRODUCTION SIGNAL",flush=True)
        return

def shared_ws_loop():
    global _ws_app,_ws_ready,_ws_epoch_app
    import websocket
    M=runner_module(); dummy_url=M["Runner"].ws_url
    # recover the same audited WS URL without constructing a Runner
    import re
    txt=(BASE/"fugle_b_data_adapter_v1.py").read_text(encoding="utf-8",errors="ignore")
    urls=re.findall(r'wss://[^"\']+',txt)
    if not urls:raise RuntimeError("Cannot recover proven Fugle WS URL")
    url=urls[0]; api=os.environ["FUGLE_API_KEY"].strip(); backoff=2
    while True:
        with _lock:_ws_subscriptions.reset();_ws_ready=False;_ws_epoch_app=None
        def on_open(ws):ws.send(json.dumps({"event":"auth","data":{"apikey":api}}))
        def on_message(ws,msg):route_message(msg,ws)
        def on_error(ws,e):print("[SHARED WS ERROR] "+repr(e),flush=True)
        def on_close(ws,*a):print("[SHARED WS] closed",flush=True)
        app=websocket.WebSocketApp(url,on_open=on_open,on_message=on_message,on_error=on_error,on_close=on_close)
        with _lock:_ws_app=app
        app.run_forever()
        with _lock:
            if _ws_app is app:
                _ws_app=None;_ws_ready=False;_ws_epoch_app=None;_ws_subscriptions.reset()
        # Before resubscribe, reconcile every active B from completed REST bars.
        with _lock:rs=list(_runners.items())
        for k,r in rs:
            try:
                with r.lock:
                    if getattr(r,"retired",False) or b_time_expired():continue
                    r.rest_reconcile("reconnect")
            except BaseException as e:print(f"[B RECONCILE FAIL CLOSED] {k}: {e}",flush=True)
        time.sleep(backoff);backoff=min(backoff*2,30)

def clock_loop():
    while True:
        maintain_ws_subscriptions()
        with _lock:rs=list(_runners.items())
        for k,r in rs:
            try:
                if b_time_expired():
                    retire_runner(k,r,reason="13:31")
                    continue
                with r.lock:
                    if getattr(r,"retired",False) or b_time_expired():continue
                    r.evaluate_completed("shared_clock_completed_minute")
            except BaseException as e:print(f"[B CLOCK FAIL CLOSED] {k}: {e}",flush=True)
        time.sleep(1)

class Handler(BaseHTTPRequestHandler):
    def log_message(self,fmt,*args):return
    def sendj(self,n,o):
        b=json.dumps(o,ensure_ascii=False).encode();self.send_response(n);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(b)));self.end_headers();self.wfile.write(b)
    def do_POST(self):
        if self.path!="/discovery":return self.sendj(404,{"ok":False})
        # Keep launch failure separate from response-socket failure. Once
        # launch_b() returns, B has already been created/subscribed; a caller
        # disconnect while writing HTTP 200 must not be mislabeled fail-closed.
        try:
            n=int(self.headers.get("Content-Length","0"))
            result=launch_b(json.loads(self.rfile.read(n)))
        except BaseException as e:
            print(f"[BRIDGE FAIL CLOSED] {type(e).__name__}: {e}",flush=True)
            try:self.sendj(400,{"ok":False,"error":f"{type(e).__name__}: {e}"})
            except (BrokenPipeError,ConnectionResetError):
                print("[BRIDGE RESPONSE DROPPED] caller disconnected after launch failure",flush=True)
            return
        try:self.sendj(200,result)
        except (BrokenPipeError,ConnectionResetError) as e:
            print(f"[BRIDGE RESPONSE DROPPED] B launch already succeeded: {type(e).__name__}: {e}",flush=True)

def serve():ThreadingHTTPServer((HOST,PORT),Handler).serve_forever()

def wait_session():
    while True:
        n=now_tpe()
        if n.time()<n.replace(hour=9,minute=0,second=0,microsecond=0).time():
            print(f"[SESSION WAIT] {n.date()} before 09:00; NO PRODUCTION SIGNAL",flush=True);time.sleep(300);continue
        if n.time()>=n.replace(hour=13,minute=30,second=0,microsecond=0).time():
            print(f"[SESSION CLOSED] {n.date()} after 13:30; NO PRODUCTION SIGNAL",flush=True);time.sleep(1800);continue
        try:
            if is_scheduled_open(n.date()):return
            print(f"[SESSION CLOSED] {n.date()} TWSE official schedule; NO PRODUCTION SIGNAL",flush=True)
        except Exception as e:print(f"[SESSION AUDIT FAILED] {e}; NO PRODUCTION SIGNAL",flush=True)
        time.sleep(300)

def _optional_chip_maintenance_tick(now):
    """Run optional chip sync from an existing maintenance loop only."""
    if os.environ.get("SNOWYOWL_MARKET_DATA_SYNC_ENABLED", "0").strip() == "1":
        try:
            from research.monthly_maintenance_report_v1 import enabled_worker_tick
            enabled_worker_tick(now, worker_globals=globals())
        except BaseException as exc:
            print(f"[MARKET DATA MAINT] isolated hook failure type={type(exc).__name__}", flush=True)
        return
    if (os.environ.get("SNOWYOWL_CHIP_SYNC_ENABLED", "0").strip() != "1"
            or (now.hour, now.minute) < (21, 0)):
        return
    try:
        from research.snowyowl_chip_daily_v1 import enabled_worker_tick
        enabled_worker_tick(now, worker_globals=globals())
    except BaseException as exc:
        print(f"[CHIP MAINT] isolated hook failure type={type(exc).__name__}", flush=True)


def _optional_f10_roster_publish(day):
    """Best-effort F10 roster sync; never gates F10, recognition, or restart."""
    if os.environ.get("F10_ROSTER_PUBLISH_ENABLED", "0").strip() != "1":
        return
    try:
        from research.f10_roster_publish_v1 import publish_once_after_f10
        state_root=Path(os.environ.get("PRODUCTION_STATE_DIR",BASE/"_production_output"))
        result=publish_once_after_f10(
            state_root/"f10_baseline_v1.sqlite3",str(day),
            state_root/"daily_maintenance_state"/f"f10_roster_{day}.json")
        print(f"[F10 ROSTER] status={result.get('status')} date={day}"
              f" reason={result.get('reason','-')}",flush=True)
    except BaseException as exc:
        print(f"[F10 ROSTER] isolated failure type={type(exc).__name__}",flush=True)


def f10_maintenance_loop():
    """Legacy F10 maintenance remains available only when sequential staging mode is OFF."""
    import subprocess
    if os.environ.get("A_DAILY_HISTORY_MAINTENANCE_ENABLED","0").strip()=="1":
        print("[F10 MAINT] managed by sequential daily updater; legacy thread disabled",flush=True)
        return
    script=BASE/"f10_baseline_store_v1.py"
    last_attempt_day=None
    first=True
    while True:
        n=now_tpe()
        after_close=(n.hour,n.minute)>=(14,30)
        should=first or (after_close and last_attempt_day!=n.date().isoformat())
        if should:
            mode="update" if after_close else "init"
            print(f"[F10 MAINT] start mode={mode}",flush=True)
            try:
                rc=subprocess.call([sys.executable,str(script),"--mode",mode,"--pause","0.15"],cwd=str(BASE),env=os.environ.copy())
                print(f"[F10 MAINT] done mode={mode} rc={rc}",flush=True)
                if rc==0 and mode=="update":
                    _optional_f10_roster_publish(n.date().isoformat())
            except BaseException as e:
                print(f"[F10 MAINT FAIL] {type(e).__name__}: {e}",flush=True)
            if after_close:last_attempt_day=n.date().isoformat()
            first=False
        # Optional module remains outside all scanner and signal paths.
        _optional_chip_maintenance_tick(n)
        time.sleep(60)

def daily_maintenance_snapshot(day, dbpath="/var/data/stock-alert/shared_history_stage_v1.sqlite3", f10path="/var/data/stock-alert/f10_baseline_v1.sqlite3"):
    """Read-only status: permit partial report only for a small, explicitly recorded isolation set."""
    import sqlite3
    with sqlite3.connect("file:"+dbpath+"?mode=ro",uri=True,timeout=3) as conn:
        conn.execute("ATTACH DATABASE ? AS f10",(str(f10path),))
        members={str(r[0]) for r in conn.execute("SELECT symbol FROM f10.member")}
        covered={str(s) for s,through in conn.execute("SELECT symbol,covered_through FROM fetch_status") if str(through)>=day}
        errors=conn.execute("SELECT symbol,error FROM fetch_error ORDER BY symbol").fetchall()
        watched=conn.execute("SELECT symbol,last_probe_result,last_probe_day FROM suspension_watch ORDER BY symbol").fetchall()
    bad={str(x[0]) for x in errors}
    watch={str(x[0]) for x in watched}
    pending=members-covered-bad-watch
    safe=bool(members) and len(bad)<=max(10,len(members)//100) and not pending and (bad|watch)<=members and all(str(x[2])==day for x in watched)
    return {"safe":safe,"universe":len(members),"covered":len(covered),"errors":errors,"watched":watched,"pending":len(pending)}


_RESTART_PROCESS_TOKEN = os.urandom(16).hex()

def _restart_line_notice(day, status, detail):
    """Send only to recognition LINE; never fall back to GROUP_ID."""
    import urllib.request
    token=(os.environ.get("LINE_CHANNEL_ACCESS_TOKEN","") or os.environ.get("LINE_TOKEN","")).strip()
    dest=os.environ.get("LINE_TO_ID","").strip()
    if not token or not dest:
        print("[DAILY RESTART LINE] unavailable: recognition credentials missing",flush=True)
        return False
    success=status=="Worker 啟動檢查通過"
    accent="#16834C" if success else "#C53030"
    heading="重啟成功" if success else "重啟狀態待確認"
    def txt(value,size="sm",color="#34475B",weight="regular"):
        return {"type":"text","text":str(value),"size":size,"color":color,"weight":weight,"wrap":True}
    card={"type":"bubble","size":"mega",
        "header":{"type":"box","layout":"vertical","backgroundColor":"#193B63","paddingAll":"16px","contents":[
            txt("系統重啟報告","lg","#FFFFFF","bold"),txt(f"{day}｜辨識系統","xs","#CBD9EC")]},
        "body":{"type":"box","layout":"vertical","spacing":"md","paddingAll":"16px","contents":[
            txt(heading,"lg",accent,"bold"),
            {"type":"separator","color":"#D7E1EB"},
            txt(f"Worker：{status}"),
            txt(f"說明：{detail}"),
            txt("辨識系統 · 自動維護","xxs","#83958A")]}}
    payload=json.dumps({"to":dest,"messages":[{"type":"flex","altText":f"辨識系統 Restart {day}：{heading}","contents":card}]},ensure_ascii=False).encode("utf-8")
    req=urllib.request.Request("https://api.line.me/v2/bot/message/push",data=payload,
        headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"},method="POST")
    try:
        with urllib.request.urlopen(req,timeout=10) as response:
            if response.status!=200:raise RuntimeError(f"LINE HTTP {response.status}")
        print(f"[DAILY RESTART LINE] sent day={day} status={status}",flush=True)
        return True
    except Exception as exc:
        print(f"[DAILY RESTART LINE] failed {type(exc).__name__}: {exc}",flush=True)
        return False

def _restart_post_boot_check():
    """Report a requested restart only after a new process passes its startup self-test."""
    root=Path("/var/data/stock-alert")/"daily_restart"
    if not root.is_dir():return
    for marker in sorted(root.glob("*.json"),reverse=True)[:2]:
        try:
            state=json.loads(marker.read_text(encoding="utf-8"))
            if state.get("status") not in {"requested","accepted"}:continue
            if not state.get("process_token") or state["process_token"]==_RESTART_PROCESS_TOKEN:continue
            # This process must have started after the accepted request.
            requested=datetime.fromisoformat(state["requested_at"])
            if not (__import__("datetime").timedelta(seconds=0) <= now_tpe() - requested <= __import__("datetime").timedelta(hours=24)):continue
            cleanup_file=Path("/var/data/stock-alert")/"daily_unknown_cleanup"/f'{state["day"]}.json'
            cleanup_summary="UNKNOWN 清理結果：未取得"
            try:
                cleanup=json.loads(cleanup_file.read_text(encoding="utf-8"))
                stats=cleanup.get("stats",{})
                cleanup_summary=f'UNKNOWN 清理完成：刪除 {stats.get("removed",0)} 筆，保留 {stats.get("kept",0)} 筆'
            except (OSError,ValueError,TypeError):
                pass
            if _restart_line_notice(state["day"],"Worker 啟動檢查通過","先前已發出 Restart 請求；新程序啟動且自我測試通過；"+cleanup_summary):
                state["status"]="verified"
                _atomic_json(marker,state)
        except Exception as exc:
            print(f"[DAILY RESTART] post-boot verification failed {type(exc).__name__}: {exc}",flush=True)

def maybe_cleanup_after_maintenance(day, stage_done, notified_at):
    """Run once after K/F10/F15 completion, during the existing restart wait."""
    if not notified_at or stage_done != {"DAILY_K", "F10"}:
        return
    now=now_tpe()
    if now.date().isoformat()!=day or not (15 <= now.hour < 23):
        return
    import f15_trajectory_store
    if not f15_trajectory_store.report_and_trajectory_complete(day):
        return
    from daily_restart_coordination import archive_restart_lock
    if not archive_restart_lock.acquire(blocking=False):
        return
    try:
        root=Path("/var/data/stock-alert")/"daily_unknown_cleanup"
        marker=root/f"{day}.json"
        if marker.exists():
            return
        import subprocess
        script=BASE/"a_unknown_daily_cleanup_v1.py"
        result=subprocess.run([sys.executable,str(script),day],cwd=str(BASE),
                              env=os.environ.copy(),capture_output=True,text=True,timeout=600)
        if result.returncode!=0:
            print(f"[UNKNOWN MAINT] failed day={day} rc={result.returncode} {result.stderr[-400:]}",flush=True)
            return
        stats=json.loads(result.stdout.strip().splitlines()[-1])
        root.mkdir(parents=True,exist_ok=True)
        _atomic_json(marker,{"day":day,"status":"completed","stats":stats})
        print(f"[UNKNOWN MAINT] completed day={day} stats={stats}",flush=True)
    except Exception as exc:
        print(f"[UNKNOWN MAINT] failed {type(exc).__name__}: {exc}",flush=True)
    finally:
        archive_restart_lock.release()

def maybe_restart_after_maintenance(day, stage_done, notified_at):
    """Restart at most once after all post-close work, never during a running stage."""
    if not notified_at or stage_done != {"DAILY_K", "F10"}:
        return
    now=now_tpe()
    if now.date().isoformat()!=day or not (15 <= now.hour < 23):
        return
    # Wait for the final market report, with an 18:10 fallback.
    from market_maintenance_delivery_v1 import STATE as market_report_state
    from daily_market_restart_gate import market_restart_ready
    ready, reason = market_restart_ready(now, day, market_report_state)
    if not ready:
        return
    # All stages, F15, UNKNOWN cleanup and archive lock must also be complete.
    import f15_trajectory_store
    if not f15_trajectory_store.report_and_trajectory_complete(day):
        return
    cleanup_marker=Path("/var/data/stock-alert")/"daily_unknown_cleanup"/f"{day}.json"
    try:
        cleanup_state=json.loads(cleanup_marker.read_text(encoding="utf-8"))
        if cleanup_state.get("day")!=day or cleanup_state.get("status")!="completed":
            print("[DAILY RESTART] UNKNOWN cleanup not verified",flush=True)
            return
    except (OSError,ValueError,TypeError):
        print("[DAILY RESTART] UNKNOWN cleanup state unavailable",flush=True)
        return
    from daily_restart_coordination import archive_restart_lock
    if not archive_restart_lock.acquire(blocking=False):
        print("[DAILY RESTART] archive busy; defer",flush=True)
        return
    try:
        marker=Path("/var/data/stock-alert")/"daily_restart"/f"{day}.json"
        if marker.exists():
            return
        # Reuse the existing maintenance gates; no additional polling or thread.
        try:
            import subprocess
            attempted=Path("/var/data/stock-alert")/"vcp_eod_attempted"/f"{day}.json"
            if not attempted.exists():
                attempted.parent.mkdir(parents=True,exist_ok=True)
                _atomic_json(attempted,{"day":day,"status":"attempted"})
                rc=subprocess.call([sys.executable,str(BASE/"vcp_eod_watchlist_v1.py"),"--day",day,"--send"],cwd=str(BASE),timeout=120)
                print(f"[VCP EOD] child exit={rc}",flush=True)
        except Exception as exc:
            print(f"[VCP EOD] failed {type(exc).__name__}: {exc}",flush=True)
        key=os.environ.get("RENDER_API_KEY","").strip()
        if not key:
            print("[DAILY RESTART] skipped: RENDER_API_KEY unavailable",flush=True)
            return
        print(f"[DAILY RESTART] market gate day={day} reason={reason}",flush=True)
        import urllib.request
        service="srv-dasvnou0tbcc7399tl90"
        req=urllib.request.Request(
            f"https://api.render.com/v1/services/{service}/restart",
            data=b"{}",method="POST",
            headers={"Authorization":f"Bearer {key}","Content-Type":"application/json"})
        # Persist the attempt before requesting restart: prevents a restart loop.
        marker.parent.mkdir(parents=True,exist_ok=True)
        _atomic_json(marker,{"day":day,"requested_at":now.isoformat(),"status":"requested","process_token":_RESTART_PROCESS_TOKEN})
        try:
            with urllib.request.urlopen(req,timeout=15) as response:
                code=response.status
            if not 200 <= code < 300:raise RuntimeError(f"Render HTTP {code}")
            _atomic_json(marker,{"day":day,"requested_at":now.isoformat(),"status":"accepted","process_token":_RESTART_PROCESS_TOKEN})
            print(f"[DAILY RESTART] accepted day={day} http={code}",flush=True)
        except Exception as exc:
            # A timeout may mean Render accepted the request and killed this process.
            # Keep the pre-request marker so the next boot can report the outcome.
            print(f"[DAILY RESTART] request uncertain {type(exc).__name__}: {exc}",flush=True)
            _restart_line_notice(day,"重啟請求結果未確認",f"{type(exc).__name__}；不自動重試")
    finally:
        archive_restart_lock.release()

def daily_history_maintenance_loop():
    """Opt-in post-close maintenance: independent daily K / F10, retry failures in 5m."""
    import subprocess
    if os.environ.get("A_DAILY_HISTORY_MAINTENANCE_ENABLED","0").strip()!="1":
        print("[A DAILY HISTORY MAINT] disabled (default)",flush=True)
        return
    daily=BASE/"research"/"a_daily_incremental_maintenance_v1.py"
    f10=BASE/"f10_baseline_store_v1.py"
    completed_day=None
    stage_done=set()
    stage_day=None
    next_retry_at=0.0
    notified_day=None
    notified_at=None
    daily_attempted=False
    # Persistent state survives Render's daily process restart.
    state_dir=Path("/var/data/stock-alert")/"daily_maintenance_state"
    while True:
        n=now_tpe()
        day=n.date().isoformat()
        if day!=stage_day:
            notified_day=None
            notified_at=None
            daily_attempted=False
            stage_day=day
            stage_done=set()
            completed_day=None
            next_retry_at=0.0
            state_file=state_dir/f"{day}.json"
            try:
                persisted=json.loads(state_file.read_text(encoding="utf-8"))
                if persisted.get("day")==day:
                    stage_done=set(persisted.get("stage_done",[])) & {"DAILY_K","F10"}
                    if persisted.get("report_sent") is True:
                        notified_day=day
                        notified_at=persisted.get("notified_at")
                    if stage_done=={"DAILY_K","F10"} and notified_day==day:
                        completed_day=day
                    print(f"[SEQUENTIAL MAINT] restored day={day} stages={sorted(stage_done)} report_sent={notified_day==day}",flush=True)
            except FileNotFoundError:
                pass
            except (OSError,ValueError,TypeError) as exc:
                print(f"[SEQUENTIAL MAINT] state restore skipped: {exc}",flush=True)
        if (n.hour,n.minute)>=(15,30) and completed_day!=day and time.monotonic()>=next_retry_at:
            try:
                if not is_scheduled_open(n.date()):
                    completed_day=day
                else:
                    tasks=(("DAILY_K",daily,[sys.executable,str(daily),"--execute"]),
                           ("F10",f10,[sys.executable,str(f10),"--mode","update","--pause","0.15"]))
                    for name,script,cmd in tasks:
                        if name in stage_done:
                            continue
                        if not script.is_file():
                            print(f"[SEQUENTIAL MAINT] {name} script missing",flush=True)
                            continue
                        print(f"[SEQUENTIAL MAINT] {name} start date={day}",flush=True)
                        try:
                            rc=subprocess.call(cmd,cwd=str(BASE),env=os.environ.copy())
                        except OSError as exc:
                            print(f"[SEQUENTIAL MAINT] {name} launch failed {type(exc).__name__}: {exc}; other stage may proceed independently",flush=True)
                            continue
                        if name=="DAILY_K":
                            daily_attempted=True
                        if rc==0:
                            stage_done.add(name)
                            state_dir.mkdir(parents=True,exist_ok=True)
                            _atomic_json(state_dir/f"{day}.json",{"day":day,"stage_done":sorted(stage_done),"report_sent":notified_day==day,"notified_at":notified_at})
                            print(f"[SEQUENTIAL MAINT] {name} completed",flush=True)
                        else:
                            print(f"[SEQUENTIAL MAINT] {name} incomplete rc={rc}; other stage may proceed independently",flush=True)
                    all_done=len(stage_done)==len(tasks)
                    partial=False
                    if daily_attempted and "F10" in stage_done and not all_done:
                        try:
                            snapshot=daily_maintenance_snapshot(day)
                            partial=snapshot["safe"] and bool(snapshot["errors"])
                        except Exception as exc:
                            print(f"[SEQUENTIAL MAINT] partial report gate unavailable: {type(exc).__name__}: {exc}",flush=True)
                    if all_done:
                        completed_day=day
                        print(f"[SEQUENTIAL MAINT] ALL COMPLETED date={day}",flush=True)
                    if all_done or partial:
                        if notified_day!=day and os.environ.get("A_DAILY_MAINT_LINE_REPORT","0")=="1":
                            try:
                                import sqlite3, urllib.request
                                dbpath="/var/data/stock-alert/shared_history_stage_v1.sqlite3"
                                with sqlite3.connect("file:"+dbpath+"?mode=ro",uri=True,timeout=3) as conn:
                                    total=conn.execute("SELECT COUNT(*) FROM fetch_status").fetchone()[0]
                                    errors=conn.execute("SELECT symbol,error FROM fetch_error ORDER BY symbol").fetchall()
                                    watched=conn.execute("SELECT symbol,last_probe_result FROM suspension_watch ORDER BY symbol").fetchall()
                                isolated={str(x[0]):str(x[1]) for x in errors}
                                isolated.update({str(x[0]):str(x[1]) for x in watched})
                                token=(os.environ.get("LINE_CHANNEL_ACCESS_TOKEN","") or os.environ.get("LINE_TOKEN","")).strip()
                                destination=os.environ.get("LINE_TO_ID","").strip()  # Explicit recognition recipient; never fall back to limit-up GROUP_ID.
                                if not token or not destination:
                                    raise RuntimeError(f"recognition LINE credentials unavailable (token_configured={bool(token)}, LINE_TO_ID_configured={bool(destination)}); refusing other GROUP_ID")
                                def flex_text(value,size="sm",color="#263C33",weight="regular",wrap=True):
                                    return {"type":"text","text":str(value),"size":size,"color":color,"weight":weight,"wrap":wrap}
                                def stat(label,value):
                                    return {"type":"box","layout":"vertical","backgroundColor":"#F1F5F2","cornerRadius":"md","paddingAll":"12px","flex":1,"contents":[flex_text(label,"xs","#61786B"),flex_text(value,"xl","#173C32","bold")]}
                                def result_row(label,value):
                                    return {"type":"box","layout":"horizontal","contents":[{"type":"box","layout":"vertical","flex":3,"contents":[flex_text(label)]},{"type":"box","layout":"vertical","flex":2,"contents":[flex_text(value,"sm","#218B51","bold")]}]}
                                watch_symbols=sorted(str(row[0]) for row in watched)
                                other_errors=sorted(str(row[0]) for row in errors)
                                anomaly="暫停交易觀察："+(", ".join(watch_symbols[:20]) or "無")
                                if len(watch_symbols)>20: anomaly+=f" 等 {len(watch_symbols)} 檔"
                                if other_errors: anomaly+="\\n資料異常："+", ".join(other_errors[:20])+(f" 等 {len(other_errors)} 檔" if len(other_errors)>20 else "")
                                card={"type":"bubble","size":"mega",
                                    "header":{"type":"box","layout":"vertical","backgroundColor":"#173C32","paddingAll":"16px","contents":[flex_text("每日資料維護報告","lg","#FFFFFF","bold"),flex_text(f"{day}｜收盤後維護","xs","#C9E1D4")]},
                                    "body":{"type":"box","layout":"vertical","spacing":"md","contents":[
                                        {"type":"box","layout":"horizontal","spacing":"sm","contents":[stat("追蹤股票",f"{total:,} 檔"),stat("暫停交易觀察",f"{len(watched)} 檔")]},
                                        flex_text("維護執行結果","md","#173C32","bold"),
                                        result_row("每日 K 線（DAILY_K）",f"⚠ {len(errors)} 檔隔離，持續重試" if partial else "✓ 完成"),
                                        result_row("F10 歷史資料","✓ 完成"),
                                        result_row("F10 維護階段","✓ 完成"),
                                        {"type":"box","layout":"vertical","backgroundColor":"#F1F5F2","cornerRadius":"md","paddingAll":"12px","contents":[flex_text("異常與觀察","sm","#173C32","bold"),flex_text(anomaly,"xs","#61786B")]},
                                        flex_text("辨識系統 · 自動維護","xxs","#83958A")
                                    ]}}
                                body=json.dumps({"to":destination,"messages":[{"type":"flex","altText":f"每日資料維護 {day}：{'部分完成，異常隔離' if partial else '已完成'}，觀察 {len(watched)} 檔","contents":card}]},ensure_ascii=False).encode("utf-8")
                                req=urllib.request.Request("https://api.line.me/v2/bot/message/push",data=body,headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"},method="POST")
                                with urllib.request.urlopen(req,timeout=10) as response:
                                    if response.status!=200: raise RuntimeError("LINE push unsuccessful")
                                try:
                                    import uuid, hashlib
                                    from money_flow_extra_receipt_v1 import capture_report
                                    if os.environ.get("MONEY_FLOW_EXTRA_RECEIPTS_ENABLED") == "1":
                                        receipt_key=str(uuid.uuid5(uuid.NAMESPACE_URL,
                                            "money-flow-daily-maintenance:"+day+":"+hashlib.sha256(json.dumps(json.loads(body)["messages"],sort_keys=True,ensure_ascii=False).encode()).hexdigest()))
                                        capture_report(report_type="daily_data_maintenance",day=day,
                                                       retry=receipt_key,messages=json.loads(body)["messages"])
                                except Exception:
                                    print("[MONEY FLOW RECEIPT FAIL] daily maintenance adapter",flush=True)
                                notified_day=day
                                notified_at=now_tpe().isoformat()
                                state_dir.mkdir(parents=True,exist_ok=True)
                                _atomic_json(state_dir/f"{day}.json",{"day":day,"stage_done":sorted(stage_done),"report_sent":True,"notified_at":notified_at})
                                print(f"[A DAILY MAINT LINE] sent day={day} partial={partial} isolated={len(isolated)}",flush=True)
                            except Exception as exc:
                                print(f"[A DAILY MAINT LINE] not sent: {type(exc).__name__}: {exc}",flush=True)
                                if all_done: completed_day=None  # Retry notification without rerunning completed maintenance stages.
                                next_retry_at=time.monotonic()+300
                    if not all_done:
                        print(f"[SEQUENTIAL MAINT] PENDING stages={','.join(name for name,_,_ in tasks if name not in stage_done)}; retry in 5m",flush=True)
                        next_retry_at=time.monotonic()+300
            except BaseException as exc:
                next_retry_at=time.monotonic()+300
                print(f"[SEQUENTIAL MAINT] FAIL {type(exc).__name__}: {exc}; retry in 5m",flush=True)
        try:
            maybe_cleanup_after_maintenance(day,stage_done,notified_at)
        except Exception as exc:
            print(f"[UNKNOWN MAINT] check failed {type(exc).__name__}: {exc}",flush=True)
        # One bounded child after existing maintenance and market report gates.
        try:
            maybe_restart_after_maintenance(day,stage_done,notified_at)
        except Exception as exc:
            print(f"[DAILY RESTART] check failed {type(exc).__name__}: {exc}",flush=True)
        # Run after the restart gate. This optional, bounded publication has a
        # separate marker and cannot change the existing DAILY_K/F10 gate.
        if "F10" in stage_done:
            _optional_f10_roster_publish(day)
        # The sequential maintenance mode disables f10_maintenance_loop, so
        # run the same opt-in hook from this already-existing loop as well.
        _optional_chip_maintenance_tick(n)
        time.sleep(60)

def self_test():
    assert launch_b({"stock_id":"3714","date":"2026-09-29","discovered_at":"10:22:05"},True)["dry_run"]
    assert key("2026-09-29","2330")=="2026-09-29|2330"
    q1=queue.Queue();q2=queue.Queue()
    _queues["2026-09-29|3714"]=q1;_queues["2026-09-29|2330"]=q2
    synthetic={"data":{"symbol":"3714","date":"2026-09-29T10:23:00+08:00","open":10,"high":11,"low":9,"close":10.5,"volume":100}}
    # Synthetic routing test is clock-independent; production 13:31 gate stays unchanged.
    from unittest.mock import patch
    with patch.dict(route_message.__globals__, {"b_time_expired": lambda now=None: False}):
        route_message(json.dumps(synthetic))
    assert q1.qsize()==1 and q2.qsize()==0
    got=q1.get_nowait();assert got["stock_id"]=="3714" and got["minute"]=="10:23:00"
    _queues.clear()
    print("[PASS] shared manager payload/dedupe key")
    print("[PASS] synthetic candle routed to correct symbol only; no cross-stock contamination")
    print("[PASS] self-test opens NO network, sends NO LINE, creates NO runner")
    print("NO PRODUCTION SIGNAL")

def a_launch_gate_once(snapshot_day, verify=None):
    """Pure decision boundary for A launch; caller handles retry and subprocess."""
    if verify is None:
        from a_history_preflight_v1 import verify_a_history
        verify=verify_a_history
    required=verify(snapshot_day)
    if not required or str(required) >= str(snapshot_day):
        raise RuntimeError("A history preflight returned invalid last completed session")
    env=os.environ.copy()
    env["A_LAST_COMPLETED_SESSION"]=str(required)
    env["A_VERIFIED_SNAPSHOT_DAY"]=str(snapshot_day)
    return env

def send_one_time_maintenance_test():
    """Explicitly armed, one-time LINE Flex smoke test; no A/B or maintenance calls."""
    if os.environ.get("A_MAINT_FLEX_SMOKE_TEST", "0") != "1":
        return
    import urllib.request
    marker=Path("/var/data/stock-alert/maint_flex_smoke_test_v1.sent")
    if marker.exists():
        print("[MAINT FLEX TEST] already sent; skipping",flush=True)
        return
    token=os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    destination=os.environ.get("LINE_TO_ID")
    if not token or not destination:
        print("[MAINT FLEX TEST] NOT SENT: missing recognition LINE credentials",flush=True)
        return
    card={"type":"bubble","size":"mega",
        "header":{"type":"box","layout":"vertical","backgroundColor":"#173C32","paddingAll":"16px","contents":[
            {"type":"text","text":"每日資料維護報告","weight":"bold","size":"lg","color":"#FFFFFF"},
            {"type":"text","text":"LINE 發送功能測試","size":"xs","color":"#C9E1D4"}]},
        "body":{"type":"box","layout":"vertical","spacing":"md","contents":[
            {"type":"text","text":"測試訊息｜發送功能驗證","weight":"bold","size":"md","color":"#173C32","wrap":True},
            {"type":"text","text":"這是一張測試卡片，不代表當日維護結果。","size":"sm","color":"#61786B","wrap":True},
            {"type":"text","text":"辨識系統 · 自動維護","size":"xxs","color":"#83958A"}]}}
    payload=json.dumps({"to":destination,"messages":[{"type":"flex","altText":"辨識系統每日維護通知測試","contents":card}]},ensure_ascii=False).encode("utf-8")
    try:
        req=urllib.request.Request("https://api.line.me/v2/bot/message/push",data=payload,headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"},method="POST")
        with urllib.request.urlopen(req,timeout=12) as response:
            if response.status!=200:
                raise RuntimeError("LINE API returned non-200")
        marker.parent.mkdir(parents=True,exist_ok=True)
        marker.write_text("sent",encoding="utf-8")
        print("[MAINT FLEX TEST] LINE API 200; one-time test sent",flush=True)
    except Exception as exc:
        print(f"[MAINT FLEX TEST] NOT SENT: {type(exc).__name__}: {exc}",flush=True)

def main():
    ap=argparse.ArgumentParser();ap.add_argument("--self-test",action="store_true");a=ap.parse_args()
    if a.self_test:self_test();return
    self_test()
    send_one_time_maintenance_test()
    preflight();STATE_ROOT.mkdir(parents=True,exist_ok=True);f14_bootstrap(now_tpe().date().isoformat());
    _restart_post_boot_check()
    print("[VCP BREAKOUT LINE] "+("ON" if VCP_BREAKOUT_LINE_ENABLED else "OFF (record only)"),flush=True)
    from money_flow_worker_bridge_v1 import start_if_enabled
    start_if_enabled(STATE_ROOT)
    threading.Thread(target=f10_maintenance_loop,name="f10-maint",daemon=True).start();threading.Thread(target=daily_history_maintenance_loop,name="a-daily-maint",daemon=True).start();wait_session()
    threading.Thread(target=serve,daemon=True).start()
    threading.Thread(target=ws_control_loop,name="b-ws-control",daemon=True).start()
    threading.Thread(target=shared_ws_loop,daemon=True).start()
    threading.Thread(target=clock_loop,daemon=True).start()
    # Limit-up notifications are owned exclusively by the web service.
    # Do not start a second monitor in this recognition worker.
    print("[GROUP LIMIT-UP] worker monitor disabled; web service is sole owner",flush=True)
    bridge=f"http://{HOST}:{PORT}/discovery"
    print("="*92);print("TREND PRODUCTION WORKER v2 | ONE SHARED WS | A=5s | P1/A/B/C | LINE="+("ON" if LINE_SEND else "DRY"));print("="*92)
    import subprocess
    while True:
        # Do not relaunch A after close; wait for the next scheduled session.
        wait_session()
        # A daily history preflight: one official calendar fetch per launch.
        # Fail closed BEFORE starting A, preventing mass WAIT_DATA/Fugle fallback.
        try:
            a_env=a_launch_gate_once(now_tpe().date().isoformat())
        except Exception as exc:
            print(f"[A HISTORY PREFLIGHT BLOCKED] {type(exc).__name__}: {exc}; NO A LAUNCH",flush=True)
            time.sleep(60)
            continue
        print(f"[A HISTORY PREFLIGHT PASS] last_completed={a_env['A_LAST_COMPLETED_SESSION']}",flush=True)
        p=subprocess.Popen([sys.executable,str(A),"--interval","5","--bridge-url",bridge],cwd=str(BASE),env=a_env)
        rc=p.wait();print(f"[A EXIT] rc={rc}; restart in 10s",flush=True);time.sleep(10)

if __name__=="__main__":main()
