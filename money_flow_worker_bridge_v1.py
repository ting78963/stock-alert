"""Opt-in, isolated publication of persisted successful LINE receipts.

No market requests or LINE sends. A failed relay never gates the Worker.
"""
from pathlib import Path
import os
import sys
import threading

_thread = None


def start_if_enabled(state_root, env=None):
    global _thread
    env = os.environ if env is None else env
    if env.get("MONEY_FLOW_PUBLISHER_ENABLED") != "1":
        return False
    try:
        # Validate configuration without contacting the cloud on the caller thread.
        from datetime import date
        required = ("MONEY_FLOW_FROM_DAY", "MONEY_FLOW_RELAY_URL",
                    "MONEY_FLOW_RELAY_PUBLISHABLE_KEY", "MONEY_FLOW_PUBLISHER_UID",
                    "MONEY_FLOW_PUBLISHER_EMAIL", "MONEY_FLOW_PUBLISHER_PASSWORD")
        if any(not env.get(k) for k in required):
            raise ValueError("configuration")
        start = env["MONEY_FLOW_FROM_DAY"]
        if date.fromisoformat(start).isoformat() != start:
            raise ValueError("date")
        root = Path(state_root).resolve() / "money_flow"
        receipts = root / "receipts"
        if _thread is not None and _thread.is_alive():
            return False
        # Existing post-success VCP/F15 hooks inherit this path in child processes.
        if env.get("MONEY_FLOW_RECEIPT_DIR") not in (None, "", str(receipts)):
            raise ValueError("conflicting receipt directory")
        env["MONEY_FLOW_RECEIPT_DIR"] = str(receipts)
        _thread = threading.Thread(target=_run, args=(Path(state_root).resolve(), root, start, env),
                                   name="money-flow-publisher", daemon=True)
        _thread.start()
        return True
    except Exception as exc:
        print("[MONEY FLOW] disabled: " + type(exc).__name__, flush=True)
        return False


def archive_staged_receipts(receipts, archive, outbox):
    """Move only durably staged originals to a private archive; never delete them."""
    from money_flow_handoff_v1 import pack, read_record
    import os
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    if receipts.is_symlink() or archive.is_symlink():
        raise ValueError("unsafe receipt storage")
    for path in receipts.iterdir():
        if path.is_symlink() or not path.is_file() or path.suffix != ".json":
            continue
        try:
            record = read_record(path)
            envelope = pack("DELIVERY", record)
            if path.name != record["source"] + "-" + record["retry"] + ".json":
                continue
            row = outbox.db.execute("SELECT digest FROM handoff_outbox WHERE id=?",
                                    (envelope["transfer_id"],)).fetchone()
            if not row or row["digest"] != envelope["digest"]:
                continue
            dest = archive / path.name
            if dest.exists():
                # An existing archive is immutable. Leave conflicts for inspection.
                if dest.is_symlink() or read_record(dest) != record:
                    continue
                continue
            os.rename(path, dest)
        except (OSError, ValueError, KeyError, TypeError):
            continue


def _run(state, root, start, env):
    # Existing research modules use local absolute imports. Import only here.
    research = str(Path(__file__).resolve().parent / "research")
    if research not in sys.path:
        sys.path.insert(0, research)
    try:
        from contextlib import closing
        from money_flow_auth_v1 import AuthError
        from money_flow_handoff_v1 import Outbox
        from money_flow_render_relay_v1 import configured_mailbox, relay_round
        from money_flow_signal_archive_v1 import TPE
        from money_flow_lock_v1 import exclusive
        from datetime import datetime
        spool = root / "spool"
        spool.mkdir(parents=True, exist_ok=True, mode=0o700)
        (root / "receipts").mkdir(parents=True, exist_ok=True, mode=0o700)
        db = spool / "publisher-watch.sqlite"
        if db.is_symlink() or spool.is_symlink() or (root / "receipts").is_symlink():
            raise ValueError("unsafe storage")
        mailbox = configured_mailbox(env)
        with exclusive(spool), closing(Outbox(db)) as outbox:
            delay = 30
            seen = {}
            stop = threading.Event()
            while True:
                try:
                    result = relay_round(state, root / "receipts", start,
                        datetime.now(TPE).date().isoformat(), outbox, mailbox, seen=seen)
                    if result["cloud_published"] or result["invalid"]:
                        print("[MONEY FLOW] " + str({k: result[k] for k in
                            ("cloud_published", "pending", "invalid")}), flush=True)
                    delay = 30
                except AuthError:
                    # A failed/uncertain token refresh requires operator repair;
                    # do not retry a potentially rotated token.
                    print("[MONEY FLOW] authentication locked; pending retained", flush=True)
                    return
                except Exception as exc:
                    print("[MONEY FLOW] retry pending: " + type(exc).__name__, flush=True)
                    delay = min(300, delay * 2)
                finally:
                    try:
                        archive_staged_receipts(root / "receipts", root / "receipt-archive", outbox)
                    except OSError:
                        print("[MONEY FLOW] receipt archive unavailable; retained", flush=True)
                stop.wait(delay)
    except Exception as exc:
        print("[MONEY FLOW] publisher stopped: " + type(exc).__name__, flush=True)
