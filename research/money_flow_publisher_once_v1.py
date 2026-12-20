"""Bounded research publisher for already-confirmed original LINE cards.
Default: offline audit; explicitly --publish for Supabase only. No Fugle or LINE.
Run separately from the production Worker; do not modify source files.
"""
import argparse
from collections import Counter
from contextlib import closing
from datetime import date, datetime
import json
import os
from pathlib import Path
import re

from money_flow_auth_v1 import scoped_mailbox
from money_flow_handoff_v1 import Outbox, pack, read_record, receive
from money_flow_mailbox_v1 import SMOKE_ID
from money_flow_signal_archive_v1 import Archive, TPE
from money_flow_lock_v1 import exclusive

MAX_DIRS = 2000

def safe_day(day):
    if date.fromisoformat(day).isoformat() != day or day > datetime.now(TPE).date().isoformat():
        raise ValueError("invalid trading day")
    return day

def stage_day(state_root, day, outbox, delivery_files=(), *, scan_b=True, seen=None):
    day = safe_day(day)
    base = Path(state_root).resolve() / "b_live_runner_v2_p1" / day
    if scan_b and (base.is_symlink() or base.parent.is_symlink() or (not base.is_dir() and not delivery_files)):
        raise ValueError("missing or unsafe B source directory")
    stats = Counter(valid=0, staged=0, duplicate=0, unsent=0, invalid=0)
    symbols = set()
    dirs = []
    for item in (base.iterdir() if scan_b and base.is_dir() else ()):
        if len(dirs) >= MAX_DIRS:
            raise ValueError("source directory exceeds bound")
        dirs.append(item)
    candidates = []
    for folder in sorted(dirs):
        if folder.is_symlink() or not folder.is_dir() or not re.fullmatch(r"[0-9A-Z]{4,8}", folder.name):
            continue
        for name in ("signal_event.json", "p1_signal_event.json"):
            path = folder / name
            if path.exists() or path.is_symlink():
                candidates.append(("B", path, folder.name))
    if len(delivery_files) > MAX_DIRS:
        raise ValueError("too many explicit receipts")
    candidates.extend(("DELIVERY", Path(path), None) for path in delivery_files)
    # Validate the same archive contract as the real consumer before publishing.
    for kind, path, symbol in candidates:
        try:
            fingerprint = None
            if seen is not None and not path.is_symlink():
                st = path.stat()
                fingerprint = (st.st_mtime_ns, st.st_size)
                if seen.get(str(path)) == fingerprint:
                    stats["duplicate"] += 1
                    continue
            if path.is_symlink() or not path.is_file():
                raise ValueError("invalid source")
            record = read_record(path)
            if not isinstance(record, dict):
                raise ValueError("invalid object")
            if kind == "B":
                if record.get("date") != day or record.get("stock_id") != symbol:
                    raise ValueError("source identity mismatch")
                if record.get("line_sent") is not True or record.get("flex_v3_sent") is not True:
                    stats["unsent"] += 1
                    continue
            elif record.get("trade_day") != day:
                raise ValueError("receipt day mismatch")
            elif record.get("kind") == "signal" and not re.fullmatch(r"[0-9A-Z]{4,8}", record.get("symbol") or ""):
                raise ValueError("invalid receipt stock identity")
            env = pack(kind, record)
            if env["transfer_id"] == SMOKE_ID:
                raise ValueError("test receipt excluded")
            with closing(Archive(":memory:")) as check:
                receive(check, env)
            changed = outbox.stage(kind, record)
            if seen is not None and fingerprint is not None:
                if len(seen) >= 6000:
                    seen.clear()
                seen[str(path)] = fingerprint
            stats["valid"] += 1
            stats["staged" if changed else "duplicate"] += 1
            if kind == "B":
                symbols.add(symbol)
            elif record["kind"] == "signal":
                symbols.add(record["symbol"])
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            stats["invalid"] += 1
    return {**stats, "b_source_present": base.is_dir(), "signal_symbols": sorted(symbols)}

def publish_pending(outbox, mailbox, limit):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1..100")
    count = 0
    for _ in range(limit):
        if outbox.deliver_once(mailbox.publish) == "EMPTY":
            break
        count += 1
    return count

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", required=True, type=Path)
    parser.add_argument("--day", required=True)
    parser.add_argument("--delivery-file", action="append", default=[], type=Path)
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--spool-dir", type=Path)
    parser.add_argument("--limit", type=int, default=40)
    args = parser.parse_args()
    try:
        day = safe_day(args.day)
        if not 1 <= args.limit <= 100:
            raise ValueError("invalid limit")
        if not args.publish:
            with closing(Outbox(":memory:")) as outbox:
                counts = stage_day(args.state_root, day, outbox, args.delivery_file)
            print(json.dumps({"mode": "AUDIT_ONLY", **counts, "cloud_published": 0}))
            return
        if args.spool_dir is None:
            raise ValueError("dedicated spool directory required")
        root = args.spool_dir.resolve()
        source = args.state_root.resolve() / "b_live_runner_v2_p1"
        if root == args.state_root.resolve() or root == source or source in root.parents:
            raise ValueError("spool must be separate from original card storage")
        root.mkdir(parents=True, exist_ok=True)
        db = root / ("publisher-" + day + ".sqlite")
        if db.is_symlink():
            raise ValueError("unsafe spool")
        from money_flow_surface_storage_v1 import secure_password
        with exclusive(root), closing(Outbox(db)) as outbox:
            counts = stage_day(args.state_root, day, outbox, args.delivery_file)
            print(json.dumps({"mode": "STAGED", **counts}), flush=True)
            mailbox = scoped_mailbox(os.environ["MONEY_FLOW_RELAY_URL"],
                os.environ["MONEY_FLOW_RELAY_PUBLISHABLE_KEY"],
                os.environ["MONEY_FLOW_PUBLISHER_UID"],
                os.environ["MONEY_FLOW_PUBLISHER_EMAIL"],
                secure_password)
            count = publish_pending(outbox, mailbox, args.limit)
            pending = outbox.db.execute("SELECT count(*) FROM handoff_outbox WHERE acked_at IS NULL").fetchone()[0]
            print(json.dumps({"cloud_published": count, "pending": pending,
                              "note": "cloud accepted, Surface receipt separately verified"}))
    except Exception:
        raise SystemExit("PUBLISHER_FAILED: check source, spool or scoped connectivity; no source changed") from None

if __name__ == "__main__":
    main()
