"""Private Supabase Data API adapter. Explicit construction only; no scheduler.
Access token provider must return a current scoped authenticated-user JWT.
Never pass a service role or secret key. No market-data access.
"""
from datetime import datetime, timezone
import json
import re
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError

from money_flow_handoff_v1 import validate, Conflict
from money_flow_signal_archive_v1 import canonical

MAX_RESPONSE = 512_000
SELECT = "transfer_id,digest,envelope,acked_at"
# Reserved one-shot test identity. Never import into the research database.
SMOKE_ID = "F15:00000000-0000-4000-8000-000000000001"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class MailboxHTTP:
    def __init__(self, project_url, publishable_key, access_token, *, timeout=8):
        if not re.fullmatch(r"https://[a-z0-9]{20}\.supabase\.co", project_url):
            raise ValueError("expected explicit Supabase project HTTPS origin")
        if not publishable_key.startswith("sb_publishable_"):
            raise ValueError("publishable key required")
        if not 1 <= timeout <= 15:
            raise ValueError("timeout outside bound")
        self.url = project_url + "/rest/v1/money_flow_mailbox"
        self.key = publishable_key
        self.token = access_token
        self.timeout = timeout
        self.opener = build_opener(NoRedirect())

    def __call__(self, method, params, body=None):
        token = self.token()
        if not isinstance(token, str) or token.count(".") != 2 or any(c.isspace() for c in token):
            raise ValueError("authenticated access token required")
        raw = None if body is None else canonical(body).encode("utf-8")
        req = Request(self.url + "?" + urlencode(params), data=raw, method=method,
                      headers={"apikey":self.key,"Authorization":"Bearer "+token,
                               "Content-Type":"application/json",
                               "Accept":"application/json","Prefer":"return=representation"})
        try:
            with self.opener.open(req, timeout=self.timeout) as res:
                data = res.read(MAX_RESPONSE+1)
                if len(data)>MAX_RESPONSE:
                    raise ValueError("mailbox response too large")
                return res.status, json.loads(data)
        except HTTPError as exc:
            # No response body, secrets or request details in error logs.
            status = exc.code
            exc.close()
            return status, None


class Mailbox:
    """Call with a bounded authenticated HTTP transport or an offline test double."""
    def __init__(self, call):
        self.call = call

    @staticmethod
    def _one(status, rows, *, accepted=(200,)):
        if status not in accepted or not isinstance(rows,list) or len(rows)>1:
            raise ValueError("mailbox request failed or ambiguous")
        return rows[0] if rows else None

    @staticmethod
    def _params(transfer_id,digest=None):
        p={"select":SELECT,"transfer_id":"eq."+transfer_id}
        if digest is not None:p["digest"]="eq."+digest
        return p

    @staticmethod
    def _verified(row):
        if not isinstance(row,dict):
            raise ValueError("missing mailbox row")
        raw=row.get("envelope")
        if not isinstance(raw,str):raise ValueError("expected canonical receipt text")
        env=validate(json.loads(raw))
        if canonical(env)!=raw:raise ValueError("noncanonical receipt text")
        if row.get("transfer_id")!=env["transfer_id"] or row.get("digest")!=env["digest"] or "acked_at" not in row:
            raise ValueError("mailbox identity mismatch")
        return env

    def publish(self,envelope):
        e=validate(envelope)
        status,rows=self.call("POST",{"select":SELECT},
                              {"transfer_id":e["transfer_id"],"digest":e["digest"],"envelope":canonical(e)})
        if status==409:
            status,rows=self.call("GET",self._params(e["transfer_id"]))
            row=self._one(status,rows)
        else:
            row=self._one(status,rows,accepted=(201,200))
        if self._verified(row)!=e:
            raise Conflict("mailbox immutable receipt conflict")
        return {"status":"ACK","transfer_id":e["transfer_id"],"digest":e["digest"]}

    def fetch(self):
        status,rows=self.call("GET",{"select":SELECT,"acked_at":"is.null",
                                     "order":"created_at.asc,transfer_id.asc","limit":"1"})
        row=self._one(status,rows)
        if row is None:return None
        if row.get("acked_at") is not None:raise ValueError("already acknowledged")
        env = self._verified(row)
        if env["transfer_id"] == SMOKE_ID:
            raise ValueError("isolated smoke receipt requires admin cleanup")
        return env

    def acknowledge(self,ack):
        if set(ack)!={"status","transfer_id","digest"} or ack["status"]!="ACK":
            raise ValueError("invalid local acknowledgement")
        if not re.fullmatch(r"(B|VCP|F15|AI|RPT):[0-9a-f-]{36}",ack["transfer_id"]) or not re.fullmatch(r"[0-9a-f]{64}",ack["digest"]):
            raise ValueError("invalid acknowledgement identity")
        p=self._params(ack["transfer_id"],ack["digest"])
        status,rows=self.call("PATCH",{**p,"acked_at":"is.null"},
                              {"acked_at":datetime.now(timezone.utc).isoformat()})
        row=self._one(status,rows)
        if row is None:
            row=self._one(*self.call("GET",p)) # lost earlier ACK response
        env=self._verified(row)
        if env["transfer_id"]!=ack["transfer_id"] or env["digest"]!=ack["digest"] or not row["acked_at"]:
            raise ValueError("mailbox did not durably acknowledge")
        return dict(ack)
