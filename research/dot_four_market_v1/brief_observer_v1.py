"""Optional observer for the existing premarket builder and sender.

No independent sends or data fetches. Integration requires the existing owner
to pass these callbacks at its current build/send points. It is not installed
in the production worker.
"""
import json
import urllib.error
import urllib.request

from engine import digest
from governance_v1 import require, utcnow


def card_target(card):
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


class BriefObserver:
    def __init__(self, builder, sender, archive, source_ref, version,
                 clock=utcnow, opener=urllib.request.urlopen, on_error=lambda _: None):
        self.builder, self.sender, self.archive = builder, sender, archive
        self.source, self.version = source_ref, version
        self.clock, self.opener, self.on_error = clock, opener, on_error
        self.generated = {}

    def error(self, exc):
        try: self.on_error(type(exc).__name__)
        except Exception: pass

    def build(self, now):
        card = self.builder(now)
        ident, generated = digest(card), self.clock()
        self.generated[ident] = generated
        try:
            require(self.source and self.version, "missing source")
            self.archive.append("brief-generated:" + digest([ident, generated]), "brief_generated",
                dict(generated_at=generated, source_ref=self.source, version=self.version, card=card))
        except Exception as exc:
            self.error(exc)
        return card

    def send(self, card):
        ident = digest(card)
        generated = self.generated.get(ident)
        status, messages = [], []
        def observe(request, *args, **kwargs):
            # Never store the request headers, destination or credentials.
            try:
                payload = json.loads(request.data)
                messages.append(payload["messages"])
            except (TypeError, ValueError, KeyError):
                pass
            try:
                response = self.opener(request, *args, **kwargs)
                status.append(response.status)
                return response
            except urllib.error.HTTPError as exc:
                status.append(exc.code)
                raise
        result = self.sender(card, opener=observe)
        if result is False:
            return result
        try:
            require(generated and self.source and self.version, "missing build provenance")
            # A retry-key 409 may refer to an earlier, different payload.
            require(status == [200] and len(messages) == 1, "accepted payload unknown")
            published = self.clock()
            day = card["altText"][:10]
            version = self.version + ":" + ident
            self.archive.append("brief-transport:" + day + ":" + ident, "brief_transport",
                dict(day=day, generated_at=generated, accepted_at=published,
                     source_ref=self.source, version=version, card=card,
                     messages=messages[0], messages_sha256=digest(messages[0])))
            self.archive.brief(day=day, flex=card, generated_at=generated,
                published_at=published, source_ref=self.source, version=version,
                target=card_target(card))
        except Exception as exc:
            # Observation failure must never cause a second LINE send.
            self.error(exc)
        return result
