"""Independent research VM: initialize local storage; serve existing private WSGI APIs.

No market poller, automatic paper decisions or production worker imports.
"""
import argparse
from contextlib import closing
import hmac
import os
from pathlib import Path
import sqlite3

from money_flow_signal_archive_v1 import Archive
from money_flow_v1 import ResearchStore
from money_flow_pipeline_v1 import Pipeline, make_read_app
from money_flow_handoff_v1 import make_ingest_app
from money_flow_paper_v1 import ensure_paper_schema


def _path(value):
    path = Path(value)
    if not path.is_absolute() or not path.parent.is_dir():
        raise ValueError("database must be an absolute path in an existing private directory")
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("database must be a regular file")
    return path


def initialize(value):
    path = _path(value)
    if not path.exists():
        # No configuration or secrets are stored in the database.
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    with closing(Archive(path)) as archive:
        ensure_paper_schema(archive.db)
    with closing(Pipeline(path)), closing(ResearchStore(path)):
        pass
    return path


def make_vm_app(path, *, read_bearer, ingest_enabled=False, ingest_bearer=None):
    path = _path(path)
    if not path.is_file():
        raise ValueError("run explicit initialization before serving")
    read = make_read_app(path, bearer=read_bearer)
    # No schema mutations during WSGI import, including on worker restart.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        required = {"events", "tracking", "flow_jobs", "flow_trends", "observations",
                    "minute_proofs", "paper_decisions", "paper_results"}
        actual = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not required <= actual:
            raise ValueError("research storage not initialized")
    ingest = None
    if ingest_enabled:
        ingest = make_ingest_app(path, bearer=ingest_bearer)
        if hmac.compare_digest(read_bearer.encode(), ingest_bearer.encode()):
            raise ValueError("read and receipt secrets must be independent")

    def app(environ, start_response):
        if environ.get("PATH_INFO") == "/receipts":
            if ingest is not None:
                return ingest(environ, start_response)
            data = b'{"error":"receipt receiver disabled"}'
            start_response("404 Not Found", [("Content-Type", "application/json"),
                           ("Cache-Control", "no-store"), ("Content-Length", str(len(data)))])
            return [data]
        return read(environ, start_response)
    return app


def app_from_env():
    enabled = os.environ.get("MONEY_FLOW_INGEST_ENABLED", "0")
    if enabled not in {"0", "1"}:
        raise ValueError("MONEY_FLOW_INGEST_ENABLED must be 0 or 1")
    return make_vm_app(os.environ["MONEY_FLOW_DB"],
                       read_bearer=os.environ["MONEY_FLOW_READ_BEARER"],
                       ingest_enabled=enabled == "1",
                       ingest_bearer=os.environ.get("MONEY_FLOW_INGEST_BEARER"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init"])
    parser.add_argument("--db", required=True)
    args = parser.parse_args()
    initialize(args.db)
    print("RESEARCH_DB_INIT_OK")
