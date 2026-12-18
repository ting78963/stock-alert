"""Native local research bootstrap. No collection, receipt ingress or trading."""
import argparse
import os
from pathlib import Path
import secrets
from wsgiref.simple_server import make_server

from money_flow_daily_backup_v1 import daily_backup
from money_flow_vm_v1 import initialize, make_vm_app


def root_path(value=None):
    if value is None:
        value = Path(os.environ["LOCALAPPDATA"]) / "MoneyFlowResearch"
    root = Path(value)
    if not root.is_absolute() or root.is_symlink():
        raise ValueError("use an absolute private local SSD directory")
    return root


def bootstrap(root):
    root = root_path(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    backups = root / "backups"
    if backups.is_symlink():
        raise ValueError("backup directory must be local")
    backups.mkdir(exist_ok=True, mode=0o700)
    token = root / "read.token"
    if token.is_symlink():
        raise ValueError("token must be a private regular file")
    if not token.exists():
        fd = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(secrets.token_urlsafe(48))
            handle.flush()
            os.fsync(handle.fileno())
    read_token(root)
    initialize(root / "research.sqlite")


def read_token(root):
    path = root / "read.token"
    if path.is_symlink() or not path.is_file():
        raise ValueError("run init first")
    token = path.read_text(encoding="ascii").strip()
    if len(token) != 64 or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for c in token):
        raise ValueError("invalid read token")
    return token


def local_app(root):
    return make_vm_app(root / "research.sqlite", read_bearer=read_token(root),
                       ingest_enabled=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "smoke-serve", "backup"])
    parser.add_argument("--root")
    args = parser.parse_args()
    root = root_path(args.root)
    if args.action == "init":
        bootstrap(root)
        print("RESEARCH_INIT_OK")
    elif args.action == "backup":
        daily_backup(root / "research.sqlite", root / "backups")
        print("RESEARCH_BACKUP_OK")
    else:
        # Local smoke endpoint only. No public binding, receipt listener or scheduler.
        with make_server("127.0.0.1", 8080, local_app(root)) as server:
            print("LOCAL_SMOKE_READY", flush=True)
            server.serve_forever()


if __name__ == "__main__":
    main()
