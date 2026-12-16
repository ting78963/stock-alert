"""Opt-in observation of urllib.Request audit events, not a rate limiter.

No key, URL, symbol, header, body or response is persisted. Default OFF.
Counts application-level outbound attempts (including urllib redirects),
not packets nor other HTTP libraries/hosts. Provider-account verification,
complete consumer inventory and clock checks remain separately required.
"""
import atexit
import json
import os
import re
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit

_CATEGORIES = {"intraday", "snapshot", "historical", "technical",
               "corporate-actions", "ownership"}
_MAX_FILE_BYTES = 4 * 1024 * 1024
_MAX_SESSIONS = 16
_STATE = None
_FORK_REGISTERED = False
_INSTALL_LOCK = threading.Lock()


def _category(url):
    p = urlsplit(url)
    if p.scheme != "https" or p.hostname != "api.fugle.tw":
        return None
    parts = p.path.split("/")
    if len(parts) >= 6 and parts[1:4] == ["marketdata", "v1.0", "stock"]:
        if parts[4] in _CATEGORIES:
            return parts[4]
    return "other"


class _Observer:
    def __init__(self, directory, source, max_bytes=_MAX_FILE_BYTES, until_ns=None):
        self.source = source
        self.session = uuid.uuid4().hex
        self.pid = os.getpid()
        self.lock = threading.Lock()
        self.sequence = self.lost = self.written = 0
        self.max_bytes = max_bytes
        self.stopped = False
        self.confirmed = False
        self.until_ns = until_ns
        self.log_mode = directory is None
        if self.log_mode:
            self.fd = 1
        else:
            path = os.path.join(directory, "fugle-usage-" + self.session + ".jsonl")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND
            self.fd = os.open(path, flags, 0o600)
        try:
            self._append("start", limit_bytes=max_bytes, until_ns=until_ns)
        except Exception:
            if not self.log_mode:
                os.close(self.fd)
            raise

    def _append(self, kind, **fields):
        row = {"kind": kind, "source": self.source, "session": self.session,
               "at_ns": time.time_ns(), "monotonic_ns": time.monotonic_ns(), **fields}
        payload = (("FUGLE_USAGE_V1 " if self.log_mode else "") + json.dumps(row, separators=(",", ":")) + "\n").encode("ascii")
        if os.write(self.fd, payload) != len(payload):
            raise OSError("short write")
        self.written += len(payload)

    def hook(self, event, args):
        # No file I/O or locks for non-urllib events, incl. os.write audit.
        if event == "stock_alert.fugle_usage.confirm":
            self.confirmed = True
            return
        if event not in ("urllib.Request", "stock_alert.fugle_usage.requests_call") or self.pid != os.getpid():
            return
        try:
            category = _category(args[0])
            if category is None:
                return
            with self.lock:
                if self.fd is None:
                    return
                if self.until_ns is not None and time.time_ns() >= self.until_ns:
                    self._finish_locked("expired")
                    return
                self.sequence += 1
                if self.stopped:
                    self.lost += 1
                    return
                # Reserve room for a single end marker.
                if self.written + 1024 >= self.max_bytes:
                    self.stopped = True
                    self.lost += 1
                    return
                try:
                    self._append("attempt", sequence=self.sequence,
                                 category=category, lost=self.lost,
                                 transport="urllib" if event == "urllib.Request" else "requests")
                except Exception:
                    self.lost += 1
                    self.stopped = True
        except Exception:
            # Telemetry must never alter the urllib request path.
            try:
                with self.lock:
                    self.lost += 1
                    self.stopped = True
            except Exception:
                pass

    def _finish_locked(self, reason):
        if self.fd is None:
            return
        try:
            self._append("end", attempts=self.sequence, lost=self.lost,
                         stopped=self.stopped, confirmed=self.confirmed,
                         reason=reason)
        except Exception:
            pass
        finally:
            if not self.log_mode:
                try:
                    os.close(self.fd)
                except OSError:
                    pass
            self.fd = None
            self.stopped = True

    def close(self):
        if self.pid != os.getpid():
            return
        with self.lock:
            self._finish_locked("process_exit")


def install_from_env():
    """Install once per process only after explicit setting of all three flags."""
    global _STATE, _FORK_REGISTERED
    if os.environ.get("FUGLE_USAGE_OBSERVE") != "1":
        return False
    with _INSTALL_LOCK:
        if _STATE is not None:
            return _STATE.confirmed and not _STATE.stopped
        source = os.environ.get("FUGLE_USAGE_SOURCE", "")
        directory = os.environ.get("FUGLE_USAGE_DIR", "")
        try:
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", source):
                raise ValueError("explicit source required")
            mode = os.environ.get("FUGLE_USAGE_MODE", "file")
            until_ns = None
            if mode == "logs":
                until_ns = int(os.environ["FUGLE_USAGE_UNTIL_EPOCH"]) * 1_000_000_000
                now = time.time_ns()
                if not now < until_ns <= now + 36 * 3600 * 1_000_000_000:
                    raise ValueError("bounded future expiry required")
                directory = None
            elif mode == "file":
                if not os.path.isabs(directory) or not os.path.isdir(directory):
                    raise ValueError("existing absolute directory required")
                # A preflight cap, not an atomic global quota across machines.
                if sum(name.startswith("fugle-usage-") and name.endswith(".jsonl")
                       for name in os.listdir(directory)) >= _MAX_SESSIONS:
                    raise ValueError("capture session cap reached")
            else:
                raise ValueError("invalid capture mode")
            _STATE = _Observer(directory, source, until_ns=until_ns)
            atexit.register(_STATE.close)
            sys.addaudithook(_STATE.hook)
            sys.audit("stock_alert.fugle_usage.confirm")
            if not _STATE.confirmed:
                _STATE.close()
                raise RuntimeError("audit hook not installed")
            if _STATE.log_mode:
                _STATE._append("ready", confirmed=True)
            if hasattr(os, "register_at_fork") and not _FORK_REGISTERED:
                os.register_at_fork(after_in_child=_reinstall_after_fork)
                _FORK_REGISTERED = True
            return True
        except Exception:
            # Fixed diagnostic only; don't expose paths or exception text.
            try:
                print("[FUGLE USAGE] observer unavailable; evidence incomplete", file=sys.stderr)
            except Exception:
                pass
            return False



def record_requests_call(url):
    """Record a known requests.get call before dispatch; no HTTP action."""
    if _STATE is not None:
        _STATE.hook("stock_alert.fugle_usage.requests_call", (url,))


def mark_requests_uncertain():
    """A redirect or transport exception can hide extra sends; invalidate evidence."""
    try:
        o = _STATE
        if o is not None and o.pid == os.getpid():
            with o.lock:
                if o.fd is not None and not o.stopped:
                    o.lost += 1
                    o._append("coverage_warning", lost=o.lost, reason="requests_dispatch_uncertain")
    except Exception:
        pass


def _reinstall_after_fork():
    """A preloaded Gunicorn master can fork without importing modules again.

    Never acquire an inherited lock. The old hook ignores this child by PID;
    the fresh child has its own sequence, lock and session identifier.
    """
    global _STATE, _INSTALL_LOCK
    old = _STATE
    _STATE = None
    _INSTALL_LOCK = threading.Lock()
    try:
        if old is not None and old.fd is not None and not old.log_mode:
            os.close(old.fd)
        install_from_env()
    except Exception:
        try:
            print("[FUGLE USAGE] child observer unavailable; evidence incomplete", file=sys.stderr)
        except Exception:
            pass
