"""Explicit one-shot consumer smoke/pull. Never requests market data."""
import argparse
import getpass
import json
import os
import warnings

from money_flow_auth_v1 import scoped_mailbox
from money_flow_pull_v1 import pull_pending
from money_flow_windows_v1 import root_path


def secure_password():
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        return getpass.getpass('Relay password (not echoed): ')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    try:
        root = root_path(args.root)
        mailbox = scoped_mailbox(os.environ["MONEY_FLOW_RELAY_URL"],
                                 os.environ["MONEY_FLOW_RELAY_PUBLISHABLE_KEY"],
                                 os.environ["MONEY_FLOW_RELAY_UID"],
                                 os.environ["MONEY_FLOW_RELAY_EMAIL"],
                                 secure_password)
        print(json.dumps(pull_pending(root, mailbox.fetch, mailbox.acknowledge,
                                      limit=args.limit)))
    except KeyboardInterrupt:
        raise SystemExit("RELAY_CANCELLED") from None
    except Exception:
        raise SystemExit("RELAY_FAILED: check initialization, scoped account and connectivity") from None


if __name__ == "__main__":
    main()
