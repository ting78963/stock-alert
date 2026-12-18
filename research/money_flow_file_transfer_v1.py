"""Explicit trusted local file transfer. No HTTP, API keys or live collector.

Digest checks integrity, not producer identity. Only use operator-controlled
source files and a private transfer channel; never accept untrusted uploads.
"""
import argparse
from contextlib import closing
import os
from pathlib import Path
import tempfile

from money_flow_handoff_v1 import pack, read_record, receive, validate
from money_flow_signal_archive_v1 import Archive, canonical
from money_flow_windows_v1 import root_path, local_app


def regular_file(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected existing regular file")
    return path


def export_receipt(kind, source, destination):
    """Pack one existing original receipt; publish only a fresh file on NTFS."""
    envelope = validate(pack(kind, read_record(regular_file(source))))
    dest = Path(destination)
    if not dest.parent.is_dir() or dest.exists() or dest.is_symlink():
        raise ValueError("destination must be a new file in an existing directory")
    fd, name = tempfile.mkstemp(prefix=".receipt-", dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(canonical(envelope).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.link(name, dest)  # atomic, no replacement; use local NTFS or ext4
        if os.name == "posix":
            fd_dir = os.open(dest.parent, os.O_RDONLY)
            try:
                os.fsync(fd_dir)
            finally:
                os.close(fd_dir)
        return envelope["digest"]
    finally:
        Path(name).unlink(missing_ok=True)


def import_receipt_file(root, source):
    """Actual import time is the availability time; retries retain original."""
    root = root_path(root)
    # Validate initialized research DB + local token without exposing either.
    local_app(root)
    envelope = validate(read_record(regular_file(source)))
    with closing(Archive(root / "research.sqlite")) as archive:
        return receive(archive, envelope)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    out = sub.add_parser("export")
    out.add_argument("--kind", choices=["B", "DELIVERY"], required=True)
    out.add_argument("--source", required=True)
    out.add_argument("--destination", required=True)
    inp = sub.add_parser("import")
    inp.add_argument("--source", required=True)
    inp.add_argument("--root")
    args = parser.parse_args()
    try:
        if args.action == "export":
            export_receipt(args.kind, args.source, args.destination)
            print("RECEIPT_EXPORT_OK")
        else:
            import_receipt_file(args.root, args.source)
            print("RECEIPT_IMPORT_ACK")
    except Exception as exc:
        # Do not echo receipt contents, paths, credentials or raw exception.
        parser.exit(1, "RECEIPT_TRANSFER_FAILED: " + type(exc).__name__ + "\n")


if __name__ == "__main__":
    main()
