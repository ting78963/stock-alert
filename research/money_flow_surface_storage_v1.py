"""Private Surface root validation, without importing the research website."""
import getpass
from pathlib import Path
import sqlite3
from contextlib import closing
import warnings


def root_path(value=None):
    if value is None:
        import os
        value = Path(os.environ["LOCALAPPDATA"]) / "MoneyFlowResearch"
    root = Path(value)
    if not root.is_absolute() or root.is_symlink():
        raise ValueError("use an absolute private local SSD directory")
    return root


def secure_password():
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass("Relay password (not echoed): ")


def local_app(root):
    # The relay only needs to verify initialization; no web app is started.
    root = root_path(root)
    token, dbpath = root / "read.token", root / "research.sqlite"
    if token.is_symlink() or not token.is_file() or dbpath.is_symlink() or not dbpath.is_file():
        raise ValueError("run initialization first")
    value = token.read_text(encoding="ascii").strip()
    if len(value) != 64 or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for c in value):
        raise ValueError("invalid read token")
    required = {"events", "tracking", "flow_jobs", "flow_trends", "observations",
                "minute_proofs", "paper_decisions", "paper_results"}
    with closing(sqlite3.connect(dbpath.as_uri() + "?mode=ro", uri=True)) as db:
        actual = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not required <= actual:
        raise ValueError("research storage not initialized")
