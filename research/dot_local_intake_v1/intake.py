"""Windows per-user, bounded DOT intake. No task-supplied commands or prompts."""
import argparse
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid

API = "https://api.github.com"
ISSUE = "/repos/ting78963/stock-alert/issues/125/comments"
AUTHOR = 285374013
OPS = ("SELF_TEST", "REPO_STATUS", "CODEX_SMOKE", "HISTORY_PROXY_VERIFY", "HANDOFF_VERIFY")
PREFIX = "DOT-INTAKE-V1 "
RECEIPT = "[DOT-INTAKE-RECEIPT] "
UTC = dt.timezone.utc


def hidden_run(*args, **kwargs):
    # pythonw has no console; console children otherwise allocate a new one.
    if os.name == "nt":
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
    return subprocess.run(*args, **kwargs)


def now():
    return dt.datetime.now(UTC).replace(microsecond=0)


def iso(t):
    return t.astimezone(UTC).isoformat().replace("+00:00", "Z")


def stamp(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def parse(comment, armed):
    if (comment.get("user", {}).get("id") != AUTHOR
        or comment.get("created_at") != comment.get("updated_at")
        or stamp(comment["created_at"]) < stamp(armed)):
        return None
    body = comment.get("body") or ""
    if not body.startswith(PREFIX) or len(body) > 400:
        return None
    try:
        obj = json.loads(body[len(PREFIX):])
        if set(obj) != {"schema", "target", "id", "scope", "operation"}:
            return None
        if (obj["schema"] != "dot-intake.v1" or obj["target"] != "HW"
            or obj["scope"] != "stock-alert-dot-research"
            or obj["operation"] not in OPS or str(uuid.UUID(obj["id"])) != obj["id"]):
            return None
        return obj
    except (ValueError, TypeError, KeyError):
        return None


def credential():
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    r = hidden_run(["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n", text=True, capture_output=True,
        env=env, timeout=20)
    fields = dict(x.split("=", 1) for x in r.stdout.splitlines() if "=" in x)
    if r.returncode or not fields.get("password"):
        raise RuntimeError("credential_unavailable")
    return fields["password"]


class GitHub:
    def __init__(self):
        self.token = credential()
        if self.request("/user").get("id") != AUTHOR:
            raise RuntimeError("identity_mismatch")

    def request(self, path, body=None):
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("invalid API path")
        req = urllib.request.Request(API + path, data=None if body is None else
            json.dumps(body).encode(), headers={"Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github+json", "User-Agent": "dot-hw-intake-v1",
            "Content-Type": "application/json"})
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                raise RuntimeError("redirect_rejected")
        with urllib.request.build_opener(NoRedirect).open(req, timeout=20) as r:
            return json.load(r)

    def comments(self, since):
        result = []
        for page in range(1, 11):
            q = urllib.parse.urlencode({"since": since, "per_page": 100, "page": page})
            rows = self.request(ISSUE + "?" + q)
            result.extend(rows)
            if len(rows) < 100:
                return result
        raise RuntimeError("pagination_limit")

    def receipt(self, key, status, comment_id):
        marker = RECEIPT + json.dumps({"id": key, "source": comment_id, "status": status},
                                      sort_keys=True, separators=(",", ":"))
        # A previous POST may have succeeded even if its response was lost.
        for c in self.comments(iso(now() - dt.timedelta(days=7))):
            if c.get("user", {}).get("id") == AUTHOR and c.get("body") == marker:
                return
        self.request(ISSUE, {"body": marker})


@contextlib.contextmanager
def lock(path):
    with open(path, "a+b") as f:
        f.seek(0, 2)
        if f.tell() == 0:
            f.write(b"0"); f.flush()
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            f.seek(0)
            if os.name == "nt":
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f, fcntl.LOCK_UN)


def database(root, initialize=False):
    db = sqlite3.connect(root / "state.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
      CREATE TABLE IF NOT EXISTS config(k TEXT PRIMARY KEY,v TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,source INTEGER UNIQUE,
        op TEXT NOT NULL,state TEXT NOT NULL,created TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY,task TEXT NOT NULL,
        source INTEGER NOT NULL,status TEXT NOT NULL,attempts INTEGER DEFAULT 0,
        sent INTEGER DEFAULT 0,UNIQUE(task,source,status));
      CREATE TABLE IF NOT EXISTS model_budget(day TEXT PRIMARY KEY);
    """)
    if initialize:
        t = iso(now())
        with db:
            db.execute("INSERT OR IGNORE INTO config VALUES ('armed',?)", (t,))
            db.execute("INSERT OR IGNORE INTO config VALUES ('cursor',?)", (t,))
    return db


def get(db, key):
    r = db.execute("SELECT v FROM config WHERE k=?", (key,)).fetchone()
    if not r:
        raise RuntimeError("not_initialized")
    return r[0]


def enqueue(db, key, source, status):
    db.execute("INSERT OR IGNORE INTO outbox(task,source,status) VALUES (?,?,?)",
               (key, source, status))


def ingest(db, comments):
    armed = get(db, "armed")
    with db:
        for c in sorted(comments, key=lambda x: (x["created_at"], x["id"])):
            obj = parse(c, armed)
            if not obj:
                continue
            key, source = obj["id"], c["id"]
            if db.execute("SELECT 1 FROM tasks WHERE source=?", (source,)).fetchone():
                continue
            if db.execute("SELECT 1 FROM tasks WHERE id=?", (key,)).fetchone():
                enqueue(db, key, source, "REJECTED_DUPLICATE")
                continue
            db.execute("INSERT INTO tasks VALUES (?,?,?,'QUEUED',?)",
                       (key, source, obj["operation"], c["created_at"]))
            enqueue(db, key, source, "ACK")


def flush(db, api):
    for row in db.execute("SELECT * FROM outbox WHERE sent=0 AND attempts<3 ORDER BY id").fetchall():
        try:
            api.receipt(row["task"], row["status"], row["source"])
        except Exception:
            with db:
                db.execute("UPDATE outbox SET attempts=attempts+1 WHERE id=?", (row["id"],))
            return False
        with db:
            db.execute("UPDATE outbox SET sent=1 WHERE id=?", (row["id"],))
    return not db.execute("SELECT 1 FROM outbox WHERE sent=0 LIMIT 1").fetchone()


def run_operation(op, repo, root, db, codex):
    if op == "SELF_TEST":
        return "DONE"
    if op == "REPO_STATUS":
        p = hidden_run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=15)
        return "DONE" if p.returncode == 0 and Path(p.stdout.strip()).resolve() == repo.resolve() else "BLOCKED"
    if op in ("HISTORY_PROXY_VERIFY", "HANDOFF_VERIFY"):
        # Fixed offline suites only. No task-provided paths, commands or prompts.
        suites = {
            "HISTORY_PROXY_VERIFY": ("research/dot_daily_proxy_20261225", "test_daily_proxy.py"),
            "HANDOFF_VERIFY": ("research", "test_money_flow_handoff_v1.py"),
        }
        directory, pattern = suites[op]
        p = hidden_run([sys.executable, "-B", "-m", "unittest", "discover", "-s",
                        str(repo / directory), "-p", pattern], cwd=repo,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, timeout=120)
        # unittest reports zero tests as success; require a nonempty executed suite.
        import re
        return "DONE" if p.returncode == 0 and re.search(rb"Ran [1-9][0-9]* tests? in", p.stderr) else "BLOCKED"
    if op != "CODEX_SMOKE":
        return "BLOCKED"
    # Model calls are bounded, fixed-prompt, and read-only. No user-provided text.
    day = iso(now())[:10]
    with db:
        if db.execute("SELECT 1 FROM model_budget WHERE day=?", (day,)).fetchone():
            return "BLOCKED"
        db.execute("INSERT INTO model_budget VALUES (?)", (day,))
    result = root / "smoke-result.tmp"
    try:
        cmd = [str(codex), "--no-daemon", "--ask-for-approval", "on-request", "exec",
            "--sandbox", "read-only", "--ephemeral", "--no-subagents", "--web-search", "disabled",
            "-C", str(repo), "-o", str(result),
            "Return exactly DOT_INTAKE_CLI_OK. Do not use tools or read files."]
        p = hidden_run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=150, cwd=repo)
        return "DONE" if p.returncode == 0 and result.exists() and result.read_text(encoding="utf8").strip() == "DOT_INTAKE_CLI_OK" else "BLOCKED"
    finally:
        result.unlink(missing_ok=True)


def verify_repo(repo, head):
    def git(*args):
        p = hidden_run(["git", "-C", str(repo), *args], capture_output=True,
                           text=True, timeout=15, check=True)
        return p.stdout.strip()
    if (Path(git("rev-parse", "--show-toplevel")).resolve() != repo.resolve()
        or git("rev-parse", "HEAD") != head
        or git("status", "--porcelain")
        or git("remote", "get-url", "origin") not in
            ("https://github.com/ting78963/stock-alert.git",
             "https://github.com/ting78963/stock-alert")):
        raise RuntimeError("repo_scope_mismatch")


def once(root, repo, codex, head):
    if (root / "DISABLED").exists():
        return
    with lock(root / "instance.lock"):
        db = database(root)
        try:
            # An interrupted execution is uncertain. Never silently run it again.
            with db:
                for t in db.execute("SELECT * FROM tasks WHERE state='RUNNING'").fetchall():
                    db.execute("UPDATE tasks SET state='BLOCKED' WHERE id=?", (t["id"],))
                    enqueue(db, t["id"], t["source"], "BLOCKED")
            api = GitHub()
            cutoff = stamp(get(db, "cursor")) - dt.timedelta(minutes=5)
            started = iso(now())
            ingest(db, api.comments(iso(cutoff)))
            with db:
                db.execute("UPDATE config SET v=? WHERE k='cursor'", (started,))
            if not flush(db, api):
                return
            t = db.execute("SELECT * FROM tasks WHERE state='QUEUED' ORDER BY created,source LIMIT 1").fetchone()
            if not t:
                return
            with db:
                enqueue(db, t["id"], t["source"], "RUNNING")
            if not flush(db, api):
                return
            with db:
                db.execute("UPDATE tasks SET state='RUNNING' WHERE id=?", (t["id"],))
            try:
                verify_repo(repo, head)
                status = run_operation(t["op"], repo, root, db, codex)
            except Exception:
                status = "BLOCKED"
            with db:
                db.execute("UPDATE tasks SET state=? WHERE id=?", (status, t["id"]))
                enqueue(db, t["id"], t["source"], status)
            flush(db, api)
        finally:
            db.close()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--state", required=True, type=Path)
    p.add_argument("--repo", required=True, type=Path)
    p.add_argument("--codex", required=True, type=Path)
    p.add_argument("--head", required=True)
    p.add_argument("--init", action="store_true")
    a = p.parse_args()
    try:
        if a.init:
            verify_repo(a.repo, a.head)
            db = database(a.state, True); db.close()
        else:
            once(a.state, a.repo, a.codex, a.head)
            health(a.state, "POLL_OK")
    except Exception as exc:
        # Never log exception messages, credentials, task bodies or subprocess output.
        if not a.init:
            health(a.state, "BLOCKED_" + type(exc).__name__)
        if sys.stdout:
            print("INTAKE_BLOCKED", type(exc).__name__)
        raise SystemExit(1) from None


def health(root, status):
    tmp = root / "health.tmp"
    tmp.write_text(json.dumps({"at": iso(now()), "status": status}), encoding="utf8")
    os.replace(tmp, root / "health.json")


if __name__ == "__main__":
    main()
