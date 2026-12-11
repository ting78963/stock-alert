import base64
import hashlib
import hmac
import os
from datetime import datetime
from zoneinfo import ZoneInfo

def handle(raw,signature,event,destination):
    secret=os.getenv("LINE_CHANNEL_SECRET","").strip()
    if not secret or not destination:
        print("[MANUAL TOPIC] missing configuration",flush=True)
        return None
    expected=base64.b64encode(hmac.new(secret.encode(),raw,hashlib.sha256).digest()).decode()
    if not signature.isascii() or not hmac.compare_digest(expected,signature):
        print("[MANUAL TOPIC] signature rejected",flush=True)
        return None
    source=event.get("source",{})
    if source.get("type")!="group" or source.get("groupId")!=destination:
        print("[MANUAL TOPIC] destination rejected",flush=True)
        return None
    event_id=event.get("webhookEventId") or event.get("message",{}).get("id")
    if not event_id:
        print("[MANUAL TOPIC] missing event identity",flush=True)
        return None
    print("[MANUAL TOPIC] authenticated command",flush=True)
    code=event["message"]["text"].strip()
    def reply(text):
        return {"type":"text","text":text}
    try:
        from fugle_web_proxy import _get
        data=_get("/intraday/ticker/"+code)
        name=str(data.get("name") or "").strip()
        if str(data.get("symbol"))!=code or not name:
            return reply("查無股票 "+code)
        from .external_dispatch import dispatch_manual
        if dispatch_manual(code,name,event_id,datetime.now(ZoneInfo("Asia/Taipei")).date().isoformat()):
            return reply(code+" "+name+" 已加入深度研究佇列，完成後將發送完整報告。")
    except Exception as exc:
        print("[MANUAL TOPIC] isolated failure",type(exc).__name__,flush=True)
    return reply("研究暫時無法受理，請稍後再試。")
