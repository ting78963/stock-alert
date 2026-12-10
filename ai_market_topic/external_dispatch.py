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
    url=os.getenv("AI_MARKET_TOPIC_QUEUE_URL","").strip()
    token=os.getenv("AI_MARKET_TOPIC_QUEUE_TOKEN","").strip()
    if not url.startswith("https://") or not token: return False
    payload={"idempotency_key":day+":"+code,"stock_id":code,"stock_name":name,"signal_date":day,"signal_time":str(event.get("recognition_time") or "")}
    req=urllib.request.Request(url,data=json.dumps(payload,ensure_ascii=False).encode(),headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"},method="POST")
    with urllib.request.urlopen(req,timeout=2) as response:
        return 200<=response.status<300
