"""One-off, local-only OAuth acceptance. Never enables the notification worker."""
import argparse
import base64
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser

from .messages import message
from .transport import Gmail, SCOPE, TOKEN_URL, request
from research.gmail_flex_preview.preview import fixtures

TPE=timezone(timedelta(hours=8))
AUTH_URL="https://accounts.google.com/o/oauth2/v2/auth"
SUBJECT="[Gmail API][測試] "
STAGES=("首次寄送","到期換發","程序重啟")

def verify(path,email_addr):
    if not re.fullmatch(r"[a-z0-9.]+@gmail\.com",email_addr):raise ValueError("use designated Gmail")
    cfg=json.loads(Path(path).read_text(encoding="utf-8"))["installed"]
    cid, secret=cfg["client_id"],cfg["client_secret"]
    if not cid.endswith(".apps.googleusercontent.com") or not secret:
        raise ValueError("not a Google Desktop client")
    state=secrets.token_urlsafe(32)
    verifier=secrets.token_urlsafe(64)
    challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    result={}
    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):
            u=urlsplit(self.path)
            q=parse_qs(u.query)
            ok=(u.path=="/" and len(q.get("state",[]))==1
                and secrets.compare_digest(q["state"][0],state))
            if ok:
                result.update(q)
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type","text/plain; charset=utf-8")
            self.send_header("Cache-Control","no-store")
            self.end_headers()
            self.wfile.write(("Authorization response received. Return to your terminal."
                              if ok else "Invalid request.").encode())
        def log_message(self,*_):
            pass  # Never emit the authorization code or query string.
    with HTTPServer(("127.0.0.1",0),Callback) as server:
        server.timeout=1
        redirect=f"http://127.0.0.1:{server.server_port}/"
        url=AUTH_URL+"?"+urlencode(dict(client_id=cid,redirect_uri=redirect,response_type="code",
                scope=SCOPE,access_type="offline",prompt="consent",login_hint=email_addr,
                state=state,code_challenge=challenge,code_challenge_method="S256"))
        if not webbrowser.open(url):
            raise RuntimeError("Open this program on the same computer as your signed-in browser.")
        deadline=time.monotonic()+240
        while not result and time.monotonic()<deadline:
            server.handle_request()
    if "code" not in result:raise RuntimeError("Google consent denied or timed out")
    data=request(TOKEN_URL,urlencode(dict(code=result["code"][0],client_id=cid,client_secret=secret,
             redirect_uri=redirect,grant_type="authorization_code",code_verifier=verifier)).encode(),
             {"Content-Type":"application/x-www-form-urlencoded"})
    if set(data.get("scope","").split())!={SCOPE} or not data.get("refresh_token"):
        raise RuntimeError("missing offline grant or unexpected scopes")
    if data.get("refresh_token_expires_in"):
        raise RuntimeError("Google issued a time-limited refresh grant; verify In production status")
    return dict(sender=email_addr,recipient=email_addr,client_id=cid,
                client_secret=secret,refresh_token=data["refresh_token"])

def emit(transport, token, label):
    day=datetime.now(TPE).date().isoformat()
    card=fixtures()[0]["P1"]
    row=dict(stock_name="示例股票 1",stock_id="0001",signal_class="P1",
             recognition_time="10:12", recognition_price=115,recognition_gain_pct=5,recognition_source="SURGE")
    msg=message(card,[row],day=day,sender=transport.sender,recipient=transport.recipient,
                job="oauth-probe-"+secrets.token_hex(12))
    msg.replace_header("Subject",SUBJECT+label)
    plain=msg.get_body(preferencelist=("plain",))
    html=msg.get_body(preferencelist=("html",))
    plain.set_content("OAuth 驗收測試，示例資料，不是真實辨識訊號。\n\n"+plain.get_content(),charset="utf-8")
    content=html.get_content()
    marker='text-align:left;">'
    html.set_content(content.replace(marker,marker+
        '<p style="color:#981B25;">OAuth 驗收測試，示例資料，不是真實辨識訊號。</p>',1),
        subtype="html",charset="utf-8")
    transport.send(msg,token)
    print(f"{label}：Gmail API 已回傳郵件 ID。",flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--desktop-client")
    p.add_argument("--mailbox")
    p.add_argument("--send-confirmed",action="store_true")
    p.add_argument("--natural-expiry",action="store_true",help="Wait the real token lifetime (~1 hour)")
    p.add_argument("--child",action="store_true",help=argparse.SUPPRESS)
    a=p.parse_args()
    if a.child:
        cfg=json.load(sys.stdin)
        g=Gmail(**cfg)
        emit(g,g.access(),STAGES[2])
        return
    if not a.desktop_client or not a.mailbox:
        p.error("--desktop-client 與 --mailbox 必填")
    cfg=verify(a.desktop_client,a.mailbox)
    offset=0
    g=Gmail(**cfg,clock=lambda:time.monotonic()+offset)
    first=g.access()
    print("Google 以 refresh token 換發 access token 成功；未輸出或保存憑證。",flush=True)
    if not a.send_confirmed:return
    emit(g,first,STAGES[0])
    if a.natural_expiry:
        # Gmail.access refreshes 60 seconds early. Wait beyond Google's full TTL.
        remaining=max(0,g.expires+62-time.monotonic())
        print(f"等實際效期結束（約 {round(remaining/60)} 分鐘）；不用重新登入。",flush=True)
        time.sleep(remaining)
    else:
        offset=max(0,g.expires+62-time.monotonic())
        print("模擬本機時鐘跨過效期；換發和寄送仍然連到真實 Google API。",flush=True)
    second=g.access()
    if second==first:raise RuntimeError("Google did not return a distinct access token")
    emit(g,second,STAGES[1])
    # Credentials stay in memory and child stdin, never in command args, a file, or logs.
    subprocess.run([sys.executable,"-m",__spec__.name,"--child"],input=json.dumps(cfg),
                   text=True,check=True)

if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print(f"驗收中止（{type(exc).__name__}），未顯示憑證。請先核對寄件備份，勿盲目重試。",file=sys.stderr)
        raise SystemExit(1)
