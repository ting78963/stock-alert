"""Observe the existing premarket send without changing or retrying it.

Only the post-delivery flush touches disk. The database contains card payloads,
never request headers, destination IDs or credentials.
"""
import hashlib
import json
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf8")).hexdigest()


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def target_from_card(card):
    found = []
    def visit(node):
        if isinstance(node, dict):
            children = node.get("contents")
            if isinstance(children, list):
                for i, child in enumerate(children[:-1]):
                    if isinstance(child, dict) and child.get("text") == "建議持股":
                        following = children[i + 1]
                        text = str(following.get("text", "")) if isinstance(following, dict) else ""
                        if text.endswith("%") and text[:-1].isdigit():
                            found.append(int(text[:-1]))
                for child in children: visit(child)
            elif isinstance(children, dict): visit(children)
            for key, value in node.items():
                if key != "contents" and isinstance(value, (dict, list)): visit(value)
        elif isinstance(node, list):
            for value in node: visit(value)
    visit(card)
    return found[0] if len(found) == 1 and 0 <= found[0] <= 100 else None


class BriefStore:
    """Append-only format compatible with the DOT brief importer."""
    def __init__(self, path):
        self.path = Path(path)

    def save(self, entries):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=0.2)
        try:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS evidence (
              id TEXT PRIMARY KEY, kind TEXT NOT NULL, available_at TEXT NOT NULL,
              digest TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS evidence_u BEFORE UPDATE ON evidence
              BEGIN SELECT RAISE(ABORT,'append only'); END;
            CREATE TRIGGER IF NOT EXISTS evidence_d BEFORE DELETE ON evidence
              BEGIN SELECT RAISE(ABORT,'append only'); END;
            """)
            with db:
                for key, kind, payload in entries:
                    old = db.execute("SELECT digest FROM evidence WHERE id=?", (key,)).fetchone()
                    h = digest(payload)
                    if old:
                        if old[0] != h: raise ValueError("immutable conflict")
                        continue
                    db.execute("INSERT INTO evidence VALUES (?,?,?,?,?)",
                               (key, kind, stamp(), h, canonical(payload)))
        finally:
            db.close()


class BriefObserver:
    def __init__(self, builder, sender, store, source_ref, version,
                 clock=stamp, opener=urllib.request.urlopen, on_error=lambda _: None):
        self.builder, self.sender, self.store = builder, sender, store
        self.source, self.version = source_ref, version
        self.clock, self.opener, self.on_error = clock, opener, on_error
        self.generated, self.entries = {}, []

    def build(self, now):
        card = self.builder(now)
        try:
            h, generated = digest(card), self.clock()
            self.generated[h] = generated
            self.entries.append(("brief-generated:" + digest([h, generated]), "brief_generated",
                dict(generated_at=generated, source_ref=self.source, version=self.version, card=card)))
        except Exception as exc:
            self._error(exc)
        return card

    def _error(self, exc):
        try: self.on_error(type(exc).__name__)
        except Exception: pass

    def send(self, card):
        statuses, messages = [], []
        def observe(request, *args, **kwargs):
            try:
                messages.append(json.loads(request.data)["messages"])
            except (TypeError, ValueError, KeyError):
                pass
            try:
                response = self.opener(request, *args, **kwargs)
                statuses.append(response.status)
                return response
            except urllib.error.HTTPError as exc:
                statuses.append(exc.code)
                raise
        result = self.sender(card, opener=observe)
        try:
            h = digest(card)
            generated = self.generated.get(h)
            if result is not False and statuses == [200] and len(messages) == 1 and generated:
                day, accepted = card["altText"][:10], self.clock()
                version = self.version + ":" + h
                transport = dict(day=day, generated_at=generated, accepted_at=accepted,
                    source_ref=self.source, version=version, card=card, messages=messages[0],
                    messages_sha256=digest(messages[0]))
                payload = dict(flex=card, trend={"waterline": {"target": target_from_card(card)}})
                brief = dict(day=day, payload=payload, generated_at=generated,
                    published_at=accepted, available_at=self.clock(), source_ref=self.source,
                    version=version, sha256=digest(payload))
                self.entries.extend([
                    ("brief-transport:" + day + ":" + h, "brief_transport", transport),
                    ("brief:" + day + ":" + version, "brief", brief)])
        except Exception as exc:
            self._error(exc)
        return result

    def flush(self):
        """Call after the existing delivery coordinator has saved its marker."""
        entries, self.entries = self.entries, []
        if not entries: return
        try:
            self.store.save(entries)
        except Exception as exc:
            self._error(exc)
