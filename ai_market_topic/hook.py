import os
import json
import logging
import threading
import urllib.request
import urllib.error
from .background import ResearchWorker

log=logging.getLogger(__name__)
_lock=threading.Lock()
_worker=None
_day=None
_seen=set()

def deliver(result):
    token=(os.getenv("LINE_CHANNEL_ACCESS_TOKEN") or os.getenv("LINE_TOKEN") or "").strip()
    dest=os.getenv("LINE_TO_ID","").strip()
    if not token or not dest: raise RuntimeError('LINE credentials unavailable')
    messages=[result["flex"]]
    headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"}
    for endpoint,payload in (("validate/push",{"messages":messages}),("push",{"to":dest,"messages":messages})):
        request_headers=dict(headers)
        if endpoint=="push" and result.get("retry_key"):
            request_headers["X-Line-Retry-Key"]=result["retry_key"]
        req=urllib.request.Request("https://api.line.me/v2/bot/message/"+endpoint,data=json.dumps(payload,ensure_ascii=False).encode(),headers=request_headers,method="POST")
        try:
            with urllib.request.urlopen(req,timeout=10) as response:
                if response.status!=200: raise RuntimeError("LINE validation or delivery failed")
        except urllib.error.HTTPError as exc:
            if endpoint=="push" and result.get("retry_key") and exc.code==409 and exc.headers.get("x-line-accepted-request-id"):
                return
            raise

def after_signal(event, name):
    global _worker,_day
    if os.getenv("AI_MARKET_TOPIC_ENABLED","0")!="1": return False
    if event.get("line_sent") is not True or event.get("signal_class") not in ("A","B","C","P1"): return False
    code=str(event.get("stock_id") or "").strip()
    day=str(event.get("date") or "")
    if not code or not day or not name: return False
    with _lock:
        if _day!=day:
            _seen.clear()
            _day=day
        if code in _seen: return False
        if _worker is None: _worker=ResearchWorker(deliver)
        accepted=_worker.submit(code,name)
        if accepted: _seen.add(code)
        return accepted
