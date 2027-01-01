"""Opt-in, local-only journal of freshly accepted LINE FLEX messages.
No network. Never use a retry/409 response to assert the original payload.
"""
from datetime import date, datetime, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import json
import errno
import os
import shutil
import tempfile
import uuid

FLAG = "MONEY_FLOW_RECEIPT_DIR"
TPE = ZoneInfo("Asia/Taipei")
MAX_BYTES = 200_000
MIN_FREE = 150 * 1024**2
MAX_CAPTURE_ATTEMPTS = 3

class ReceiptDiskReserveError(OSError):
    def __init__(self, free):
        super().__init__(errno.ENOSPC, "receipt disk reserve")
        self.free = free


def _stamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp requires timezone")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")

def _signal_time(day, value):
    if "T" in value or " " in value:
        dt = datetime.fromisoformat(value)
    else:
        dt = datetime.combine(date.fromisoformat(day), time.fromisoformat(value))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TPE)
    if dt.astimezone(TPE).date().isoformat() != day:
        raise ValueError("recognition date mismatch")
    return _stamp(dt)

def make_receipt(*, source, kind, day, retry, messages, offset=0, total=1,
                 event=None, published_at=None):
    if (source, kind) not in {("VCP","signal"), ("VCP","eod"), ("F15","eod")}:
        raise ValueError("unsupported delivery")
    if date.fromisoformat(day).isoformat() != day or str(uuid.UUID(retry)) != retry:
        raise ValueError("invalid delivery identity")
    if not isinstance(messages,list) or not 1 <= len(messages) <= 5 or not isinstance(offset,int) or not isinstance(total,int) or not 0 <= offset < total or offset+len(messages)>total:
        raise ValueError("invalid page range")
    for msg in messages:
        if not isinstance(msg,dict) or set(msg)!={"type","altText","contents"} or msg["type"]!="flex" or not isinstance(msg["altText"],str) or not isinstance(msg["contents"],dict) or msg["contents"].get("type") not in {"bubble","carousel"}:
            raise ValueError("not original FLEX object")
    pub = _stamp(published_at or datetime.now(timezone.utc))
    if day > datetime.fromisoformat(pub).astimezone(TPE).date().isoformat():
        raise ValueError("future report day")
    symbol, context, signal_at = None, {}, pub
    if kind == "signal":
        if not isinstance(event,dict) or event.get("date") != day or not isinstance(event.get("stock_id"),str) or not event["stock_id"]:
            raise ValueError("invalid VCP event")
        if offset != 0 or total != 1:
            raise ValueError("signal is a single card")
        symbol = event["stock_id"]
        signal_at = _signal_time(day,event["recognition_time"])
        if signal_at > pub:
            raise ValueError("future recognition time")
        context = {k:event[k] for k in ("name","pivot","price","change_pct","vol_ratio","volume_zhang","recognition_time") if k in event}
    return {"schema":"money_flow_delivery_receipt_v1","source":source,"kind":kind,
            "trade_day":day,"retry":retry,"offset":offset,"total":total,"symbol":symbol,
            "signal_at":signal_at,"published_at":pub,"context":context,"messages":messages}

def save_receipt(root, receipt):
    root = Path(root)
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    free = shutil.disk_usage(root).free
    if free < MIN_FREE:
        raise ReceiptDiskReserveError(free)
    raw = json.dumps(receipt,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    if len(raw)>MAX_BYTES:
        raise ValueError("receipt exceeds bound")
    # Immutable filename per LINE operation. A retry cannot replace evidence.
    final = root / (receipt["source"]+"-"+receipt["retry"]+".json")
    fd,tmp = tempfile.mkstemp(prefix=".receipt-",dir=root)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(tmp,final)
        except FileExistsError:
            old=json.loads(final.read_bytes())
            # Arrival timestamp of a subsequent call must not replace the original.
            compare_keys=("schema","source","kind","trade_day","retry","offset","total","symbol","context","messages")
            if any(old[k]!=receipt[k] for k in compare_keys):
                raise ValueError("immutable receipt conflict")
            if receipt["kind"]=="signal" and old["signal_at"]!=receipt["signal_at"]:
                raise ValueError("immutable signal time conflict")
            return False
        return True
    finally:
        os.unlink(tmp)

def capture_if_enabled(**kwargs):
    root=os.environ.get(FLAG,"").strip()
    if not root:
        return False
    try:
        # Freeze the accepted payload and time once. Retrying receipt storage
        # never retries LINE or re-renders the accepted messages.
        receipt = make_receipt(**kwargs)
        for attempt in range(1, MAX_CAPTURE_ATTEMPTS + 1):
            try:
                return save_receipt(root, receipt)
            except ReceiptDiskReserveError as exc:
                print("[MONEY FLOW RECEIPT FAIL] reason=disk_reserve "
                      f"source={receipt['source']} day={receipt['trade_day']} "
                      f"free_bytes={exc.free} reserve_bytes={MIN_FREE}", flush=True)
                return False
            except OSError as exc:
                # Only bounded transient I/O retries. Capacity, permission,
                # and read-only failures require operator action, not spinning.
                if exc.errno in (errno.EINTR, errno.EAGAIN, errno.EBUSY, errno.EIO) and attempt < MAX_CAPTURE_ATTEMPTS:
                    continue
                print("[MONEY FLOW RECEIPT FAIL] reason=storage_io "
                      f"source={receipt['source']} day={receipt['trade_day']} "
                      f"errno={exc.errno} attempts={attempt}", flush=True)
                return False
    except Exception as exc:
        # Do not log recipient IDs, tokens, card content, or exception paths.
        print("[MONEY FLOW RECEIPT FAIL] "+type(exc).__name__,flush=True)
        return False
