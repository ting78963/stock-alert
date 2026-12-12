"""Single-recipient Gmail OAuth transport; never log tokens or provider payloads."""
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from research.gmail_flex_preview.render import gmail_payload

SCOPE="https://www.googleapis.com/auth/gmail.send"
TOKEN_URL="https://oauth2.googleapis.com/token"
SEND_ROOT="https://gmail.googleapis.com/gmail/v1/users"

class TokenFailure(Exception):
    """Send not attempted; safe to try acquiring a token again."""

class SendFailure(Exception):
    def __init__(self,state,reason):
        super().__init__(reason)
        self.state,self.reason=state,reason

def request(url,body,headers):
    req=urllib.request.Request(url,data=body,headers=headers,method="POST")
    with urllib.request.urlopen(req,timeout=8) as res:
        return json.loads(res.read(65536))

class Gmail:
    def __init__(self, sender, recipient, client_id, client_secret, refresh_token, *,
                 http=request, clock=time.monotonic):
        self.sender,self.recipient=sender,recipient
        self.credentials=dict(client_id=client_id,client_secret=client_secret,
                              refresh_token=refresh_token,grant_type="refresh_token")
        self.http,self.clock=http,clock
        self.token=None
        self.expires=0

    def access(self):
        if self.token and self.clock()<self.expires:
            return self.token
        try:
            response=self.http(TOKEN_URL,urllib.parse.urlencode(self.credentials).encode(),
                               {"Content-Type":"application/x-www-form-urlencoded"})
            token=response.get("access_token")
            ttl=float(response["expires_in"])
            scopes=response.get("scope")
            if not token or not 60<ttl<=86400 or (scopes and set(scopes.split())!={SCOPE}):
                raise ValueError("invalid token or scope")
        except Exception:
            raise TokenFailure("oauth_refresh") from None
        self.token,self.expires=token,self.clock()+ttl-60
        return token

    def send(self,msg,token):
        if (str(msg["From"])!=self.sender or str(msg["To"])!=self.recipient or
                any(msg[h] for h in ("Cc","Bcc")) or list(msg.iter_attachments())):
            raise SendFailure("rejected","destination_or_attachment")
        try:
            response=self.http(f"{SEND_ROOT}/{urllib.parse.quote(self.sender,safe='')}/messages/send",
                json.dumps(gmail_payload(msg)).encode(),
                {"Authorization":"Bearer "+token,"Content-Type":"application/json"})
            if not isinstance(response.get("id"),str) or not response["id"]:
                raise SendFailure("uncertain","missing_provider_id")
            return response["id"]
        except urllib.error.HTTPError as e:
            # Only explicit rejection by Gmail is automatically retried.
            if e.code==401:
                self.token=None
                raise SendFailure("retry","http_401") from None
            if e.code==429:
                raise SendFailure("retry","http_429") from None
            if e.code in (400,403,404):
                raise SendFailure("rejected",f"http_{e.code}") from None
            raise SendFailure("uncertain",f"http_{e.code}") from None
        except SendFailure: raise
        except Exception:
            raise SendFailure("uncertain","transport_or_response") from None
