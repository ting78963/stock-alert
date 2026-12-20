"""Scoped Supabase Auth session, explicit opt-in. No market API or disk secrets."""
import base64
import json
import re
import threading
import time
import uuid
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from money_flow_mailbox_v1 import MailboxHTTP, Mailbox, NoRedirect

MAX_AUTH_RESPONSE = 64_000


class AuthError(RuntimeError):
    """Sanitized error: never include token, password or server body."""


class TokenHTTP:
    def __init__(self, project_url, publishable_key, *, timeout=8):
        if not re.fullmatch(r"https://[a-z0-9]{20}\.supabase\.co", project_url):
            raise ValueError("expected explicit Supabase HTTPS origin")
        if not re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]+", publishable_key):
            raise ValueError("publishable key required")
        if not 1 <= timeout <= 15:
            raise ValueError("timeout outside bound")
        self.issuer = project_url + "/auth/v1"
        self.key = publishable_key
        self.timeout = timeout
        self.opener = build_opener(NoRedirect())

    def __call__(self, grant, payload):
        if grant not in ("password", "refresh_token"):
            raise ValueError("unsupported grant")
        req = Request(self.issuer + "/token?grant_type=" + grant,
                      data=json.dumps(payload).encode(), method="POST",
                      headers={"apikey": self.key, "Content-Type": "application/json",
                               "Accept": "application/json"})
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                raw = response.read(MAX_AUTH_RESPONSE + 1)
                if response.status != 200 or len(raw) > MAX_AUTH_RESPONSE:
                    raise AuthError("auth response rejected")
                return json.loads(raw)
        except HTTPError as exc:
            exc.close()
            raise AuthError("auth request rejected") from None
        except Exception:
            raise AuthError("auth transport or response failed") from None


class Session:
    """One principal per process. Failed refresh locks session until restart."""
    def __init__(self, call, issuer, uid, email, password, *, clock=time.monotonic):
        if not re.fullmatch(r"https://[a-z0-9]{20}\.supabase\.co/auth/v1", issuer):
            raise ValueError("invalid auth issuer")
        self.uid = str(uuid.UUID(uid))
        if not isinstance(email, str) or "@" not in email or not callable(password):
            raise ValueError("email and password provider required")
        self.call, self.issuer, self.email = call, issuer, email
        self.password, self.clock = password, clock
        self.lock = threading.RLock()
        self.access = self.refresh = None
        self.until = 0
        self.failed = False

    def _accept(self, data, started):
        # JWT claims are only a local consistency check. Supabase verifies
        # the signature and enforces RLS on every real mailbox request.
        access, refresh = data["access_token"], data["refresh_token"]
        expiry = data["expires_in"]
        if (not isinstance(access, str) or access.count(".") != 2
                or any(c.isspace() for c in access)
                or not isinstance(refresh, str) or not refresh
                or type(expiry) is not int or not 1 <= expiry <= 86400
                or data["user"]["id"] != self.uid):
            raise AuthError("unexpected auth session")
        part = access.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        if (claims.get("sub") != self.uid or claims.get("role") != "authenticated"
                or claims.get("iss") != self.issuer):
            raise AuthError("unexpected auth principal")
        until = started + expiry - min(60, expiry / 2)
        if self.clock() >= until:
            raise AuthError("auth session already expired")
        self.access, self.refresh, self.until = access, refresh, until
        return access

    def __call__(self):
        with self.lock:
            if self.failed:
                raise AuthError("session locked; restart after checking credentials")
            if self.access and self.clock() < self.until:
                return self.access
            try:
                started = self.clock()
                if self.refresh:
                    data = self.call("refresh_token", {"refresh_token": self.refresh})
                else:
                    pw = self.password()
                    if not isinstance(pw, str) or not pw:
                        raise AuthError("password not available")
                    data = self.call("password", {"email": self.email, "password": pw})
                return self._accept(data, started)
            except Exception:
                # A lost refresh response may already have rotated its token.
                # Never retry the stale token or silently re-login.
                self.access = self.refresh = None
                self.until = 0
                self.failed = True
                raise AuthError("auth session failed; explicit restart required") from None


def scoped_mailbox(project_url, key, uid, email, password):
    transport = TokenHTTP(project_url, key)
    session = Session(transport, transport.issuer, uid, email, password)
    return Mailbox(MailboxHTTP(project_url, key, session))
