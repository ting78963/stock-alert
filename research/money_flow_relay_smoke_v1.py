"""Explicit live two-account test. Test-only F15 fixture, isolated SQLite.
No LINE, market API, real research database or formal Worker access.
Requires administrator cleanup of the exact reserved cloud row afterward.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import getpass
import os
from pathlib import Path
import tempfile
import sys
import warnings

from money_flow_auth_v1 import scoped_mailbox
from money_flow_mailbox_v1 import SMOKE_ID, SELECT
from money_flow_handoff_v1 import pack, receive
from money_flow_signal_archive_v1 import Archive
sys.path.append(str(Path(__file__).resolve().parents[1]))
from money_flow_delivery_receipt_v1 import make_receipt


def fixture():
    return pack("DELIVERY", make_receipt(source="F15", kind="eod", day="2020-01-01",
        retry=SMOKE_ID.split(":")[1], published_at=datetime(2020,1,1,tzinfo=timezone.utc),
        messages=[{"type":"flex","altText":"SMOKE ONLY - NOT A REAL SIGNAL",
                   "contents":{"type":"bubble","body":{"type":"box","layout":"vertical",
                       "contents":[{"type":"text","text":"TRANSPORT TEST ONLY"}]}}}]))


def exact(mailbox, env):
    row = mailbox._one(*mailbox.call("GET", mailbox._params(env["transfer_id"])))
    if row is not None and mailbox._verified(row) != env:
        raise ValueError("reserved test identity conflict")
    return row


def run(publisher, consumer, report=print):
    env = fixture()
    # Check both real identities before creating any cloud test row.
    for mb in (publisher, consumer):
        row = mb._one(*mb.call("GET", {"select":SELECT,"transfer_id":"neq."+SMOKE_ID,
                                      "acked_at":"is.null","limit":"1"}))
        if row is not None:
            raise ValueError("real pending receipts exist; smoke refused")
        exact(mb, env)
    report("BOTH_ACCOUNTS_CONNECTED")
    # A fresh temporary directory is never the live research root.
    with tempfile.TemporaryDirectory(prefix="money-flow-isolated-smoke-") as root:
        with closing(Archive(Path(root)/"smoke.sqlite")) as archive:
            ack = publisher.publish(env)
            if publisher.publish(env) != ack:
                raise ValueError("publisher retry mismatch")
            report("PUBLISH_AND_RETRY_OK")
            row = exact(consumer, env)
            if row is None:
                raise ValueError("cloud receipt missing")
            downloaded = consumer._verified(row)
            if receive(archive, downloaded) != ack:
                raise ValueError("local ACK mismatch")
            first = archive.db.execute("select received_at from events").fetchone()[0]
            if receive(archive, downloaded) != ack:
                raise ValueError("local retry ACK mismatch")
            rows = archive.db.execute("select received_at from events").fetchall()
            if len(rows)!=1 or rows[0][0]!=first or archive.tracking_intents():
                raise ValueError("test import was not isolated/idempotent")
            report("LOCAL_PERSIST_AND_DEDUP_OK")
            if consumer.acknowledge(ack)!=ack or consumer.acknowledge(ack)!=ack:
                raise ValueError("cloud ACK retry mismatch")
            if not exact(consumer,env)["acked_at"]:
                raise ValueError("cloud ACK not persisted")
            report("CLOUD_ACK_AND_RETRY_OK")
    report("RELAY_SMOKE_PASS (test row requires admin cleanup)")


def password(label):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(label + " password (not echoed): ")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publisher-uid",required=True)
    parser.add_argument("--publisher-email",required=True)
    args=parser.parse_args()
    try:
        url=os.environ["MONEY_FLOW_RELAY_URL"]
        key=os.environ["MONEY_FLOW_RELAY_PUBLISHABLE_KEY"]
        uid=os.environ["MONEY_FLOW_RELAY_UID"]
        email=os.environ["MONEY_FLOW_RELAY_EMAIL"]
        if uid==args.publisher_uid or email.lower()==args.publisher_email.lower():
            raise ValueError("two separate accounts required")
        pub=scoped_mailbox(url,key,args.publisher_uid,args.publisher_email,lambda:password("Render publisher"))
        con=scoped_mailbox(url,key,uid,email,lambda:password("Surface consumer"))
        run(pub,con)
    except KeyboardInterrupt:
        raise SystemExit("RELAY_SMOKE_CANCELLED: report before ordinary pull") from None
    except Exception:
        raise SystemExit("RELAY_SMOKE_FAILED: report before ordinary pull") from None


if __name__=="__main__":
    main()
