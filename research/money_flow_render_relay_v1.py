"""Opt-in automatic receipt relay. Independent of scanner, LINE and Fugle.
Reads real persisted B success cards and original VCP/F15 receipt files only.
A dedicated scoped publisher password is supplied by the process environment.
"""
import argparse
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import time

from money_flow_auth_v1 import AuthError, scoped_mailbox
from money_flow_handoff_v1 import Outbox, read_record
from money_flow_publisher_once_v1 import safe_day, stage_day, publish_pending
from money_flow_signal_archive_v1 import TPE
from money_flow_lock_v1 import exclusive

MAX_RECEIPTS = 2000
MAX_DAYS = 7
ENV_KEYS = ("MONEY_FLOW_RELAY_URL", "MONEY_FLOW_RELAY_PUBLISHABLE_KEY",
            "MONEY_FLOW_PUBLISHER_UID", "MONEY_FLOW_PUBLISHER_EMAIL",
            "MONEY_FLOW_PUBLISHER_PASSWORD")


def configured_mailbox(env):
    if env.get("MONEY_FLOW_PUBLISHER_ENABLED") != "1":
        raise ValueError("publisher disabled")
    if any(not env.get(key) for key in ENV_KEYS):
        raise ValueError("publisher configuration incomplete")
    if env.get("MONEY_FLOW_RELAY_UID") == env["MONEY_FLOW_PUBLISHER_UID"]:
        raise ValueError("publisher and consumer must be separate")
    return scoped_mailbox(*(env[k] for k in ENV_KEYS[:4]), lambda: env[ENV_KEYS[4]])


def receipt_groups(root, start, today):
    """Flat immutable journal; bound the work and reject non-receipt files."""
    groups = defaultdict(list)
    invalid = 0
    if root is None:
        return groups, invalid
    root = Path(root)
    if root.is_symlink():
        raise ValueError("unsafe receipt root")
    if not root.exists():
        return groups, invalid
    if not root.is_dir():
        raise ValueError("receipt root not directory")
    for i, path in enumerate(root.iterdir(), 1):
        if i > MAX_RECEIPTS:
            raise ValueError("receipt journal exceeded audit bound")
        if not re.fullmatch(r"(VCP|F15|AI|RPT)-[0-9a-f-]{36}\.json", path.name):
            continue
        try:
            if path.is_symlink() or not path.is_file():
                raise ValueError("unsafe receipt")
            r = read_record(path)
            day = r["trade_day"]
            if path.name != r["source"] + "-" + r["retry"] + ".json":
                raise ValueError("receipt name mismatch")
            if date.fromisoformat(day).isoformat() != day or day > today:
                raise ValueError("invalid receipt day")
            if start <= day:
                groups[day].append(path)
        except (OSError, ValueError, TypeError, KeyError):
            invalid += 1
    return groups, invalid


def relay_round(state_root, receipt_root, start, today, outbox, mailbox, *, limit=20, seen=None):
    start, today = safe_day(start), safe_day(today)
    if start > today:
        raise ValueError("start date after today")
    outbox.db.execute("CREATE TABLE IF NOT EXISTS relay_cursor (id INTEGER PRIMARY KEY CHECK(id=1), day TEXT NOT NULL, start TEXT NOT NULL)")
    row = outbox.db.execute("SELECT day,start FROM relay_cursor WHERE id=1").fetchone()
    if row and row["start"] != start:
        raise ValueError("start date changed for persistent spool")
    # Re-read previous day because a late write may arrive around midnight.
    first = max(date.fromisoformat(start), date.fromisoformat(row["day"])-timedelta(days=1)) if row else date.fromisoformat(start)
    stop = min(date.fromisoformat(today), first+timedelta(days=MAX_DAYS-1))
    if first > stop:
        raise ValueError("invalid cursor")
    groups, malformed = receipt_groups(receipt_root, start, today)
    totals = {"staged":0, "duplicate":0, "invalid":malformed, "unsent":0}
    for i in range((stop-first).days+1):
        day = (first+timedelta(days=i)).isoformat()
        base = Path(state_root) / "b_live_runner_v2_p1" / day
        if base.is_symlink() or base.parent.is_symlink():
            raise ValueError("unsafe B source")
        if base.is_dir():
            counts = stage_day(state_root, day, outbox, groups.pop(day, []), seen=seen)
            for k in totals:
                totals[k] += counts[k]
    # Late EOD or VCP source may arrive for days outside the B cursor.
    for day, paths in sorted(groups.items()):
        counts = stage_day(state_root, day, outbox, paths, scan_b=False, seen=seen)
        for k in totals:
            totals[k] += counts[k]
    # Advance only once all original files in the bounded range were inspected.
    # Staged pending records are durable before the cursor advances.
    outbox.db.execute("INSERT INTO relay_cursor VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET day=excluded.day", (stop.isoformat(), start))
    count = publish_pending(outbox, mailbox, limit)
    pending = outbox.db.execute("SELECT count(*) FROM handoff_outbox WHERE acked_at IS NULL").fetchone()[0]
    return {**totals,"cloud_published":count,"pending":pending,"cursor":stop.isoformat(),
            "surface_ack_verified":False}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", required=True, type=Path)
    parser.add_argument("--receipt-root", type=Path)
    parser.add_argument("--spool-dir", required=True, type=Path)
    parser.add_argument("--from-day", required=True)
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--once", action="store_true")
    args=parser.parse_args()
    try:
        if not 30 <= args.interval <= 300:
            raise ValueError("interval outside bound")
        start=safe_day(args.from_day)
        root=args.spool_dir.resolve()
        state=args.state_root.resolve()
        source=state/"b_live_runner_v2_p1"
        receipt=args.receipt_root.resolve() if args.receipt_root else None
        if not state.is_dir() or root == state or root == source or source in root.parents:
            raise ValueError("invalid or overlapping directories")
        if receipt and (root == receipt or receipt in root.parents or root in receipt.parents):
            raise ValueError("receipt and spool must be separate")
        mailbox=configured_mailbox(os.environ)
        root.mkdir(parents=True, exist_ok=True)
        db=root/"publisher-watch.sqlite"
        if db.is_symlink():
            raise ValueError("unsafe spool")
        with exclusive(root), closing(Outbox(db)) as outbox:
            while True:
                try:
                    result=relay_round(state,receipt,start,datetime.now(TPE).date().isoformat(),outbox,mailbox)
                    print("[MONEY FLOW RELAY] "+json.dumps(result),flush=True)
                except AuthError:
                    # Session is intentionally locked after failed authentication;
                    # operator must repair credentials and explicitly restart.
                    raise
                except Exception:
                    print("[MONEY FLOW RELAY] ROUND_FAILED; pending retained",flush=True)
                    if args.once:
                        raise
                if args.once:
                    return
                time.sleep(args.interval)
    except Exception:
        raise SystemExit("MONEY_FLOW_RELAY_STOPPED: check configuration or source; no source changed") from None

if __name__=="__main__":
    main()
