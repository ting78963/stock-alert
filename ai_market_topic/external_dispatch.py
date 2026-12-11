"""External research handoff; no AI dependencies in recognition process."""
import json
import os
import urllib.request

def dispatch(event,name):
    if os.getenv("AI_MARKET_TOPIC_ENABLED","0")!="1": return False
    if event.get("line_sent") is not True or event.get("signal_class") not in ("A","B","C","P1"): return False
    code=str(event.get("stock_id") or "").strip()
    day=str(event.get("date") or "").strip()
    if not code or not day or not name: return False
    url="https://api.github.com/repos/ting78963/snowyowl-chip-probe-test/issues"
    token=os.getenv("AI_MARKET_TOPIC_QUEUE_TOKEN","").strip()
    if not token: return False
    payload={"idempotency_key":day+":"+code,"stock_id":code,"stock_name":name,"signal_date":day,"signal_time":str(event.get("recognition_time") or "")}
    return _post_issue(day+":"+code,payload)

def _post_issue(key,payload):
    url="https://api.github.com/repos/ting78963/snowyowl-chip-probe-test/issues"
    token=os.getenv("AI_MARKET_TOPIC_QUEUE_TOKEN","").strip()
    if not token: return False
    req=urllib.request.Request(url,data=json.dumps({"title":"AI_TOPIC_QUEUE "+key,"body":json.dumps(payload,ensure_ascii=False)},ensure_ascii=False).encode(),headers={"Authorization":"Bearer "+token,"Content-Type":"application/json","Accept":"application/vnd.github+json"},method="POST")
    with urllib.request.urlopen(req,timeout=2) as response:
        return 200<=response.status<300

def dispatch_manual(code,name,event_id,day):
    import hashlib
    if os.getenv("AI_MANUAL_TOPIC_ENABLED","0")!="1" or not event_id or not code or not name: return False
    key=hashlib.sha256(event_id.encode()).hexdigest()
    return _post_issue("manual:"+key,{"request_type":"manual_deep","event_id":key,"stock_id":code,"stock_name":name,"signal_date":day})

# One bounded network worker; no research imports in Render.
import queue
import threading
_jobs=queue.Queue(maxsize=32)
_lock=threading.Lock()
_thread=None

def _consume():
    while True:
        event,name=_jobs.get()
        try:
            if not dispatch(event,name):
                print("[AI TOPIC] handoff not accepted",flush=True)
        except Exception as exc:
            print("[AI TOPIC] isolated handoff failure:",type(exc).__name__,flush=True)
        finally:
            _jobs.task_done()

def submit(event,name):
    global _thread
    if os.getenv("AI_MARKET_TOPIC_ENABLED","0")!="1": return False
    with _lock:
        if _thread is None or not _thread.is_alive():
            _thread=threading.Thread(target=_consume,daemon=True,name="ai-topic-handoff")
            _thread.start()
    try:
        _jobs.put_nowait(({k:event.get(k) for k in ("line_sent","signal_class","stock_id","date","recognition_time")},name))
        return True
    except queue.Full:
        print("[AI TOPIC] handoff queue full",flush=True)
        return False
