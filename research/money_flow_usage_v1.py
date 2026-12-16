"""Research-only passive HTTP attempt measurement and offline peak analysis.

No network or production hook. A future reviewed caller invokes record()
at each outbound attempt, including retries, not merely successful responses.
No URL, symbol, key, query, body or headers are emitted.
Observed counts are not provider-confirmed account quota evidence.
"""
import re
import time
from collections import Counter, deque
from urllib.parse import urlsplit

CATEGORIES = frozenset(("intraday", "snapshot", "historical", "technical",
                        "corporate-actions", "ownership", "other"))
TOKEN = re.compile(r"^[a-zA-Z0-9_.-]{1,80}$")
NS = 1_000_000_000


def request_category(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "api.fugle.tw":
        return None
    # Different asset classes may have different provider rate groups.
    path = parts.path.split("/")
    if len(path) >= 6 and path[1:4] == ["marketdata", "v1.0", "stock"]:
        return path[4] if path[4] in CATEGORIES else "other"
    return "other"


class AttemptRecorder:
    """O(1) per process. Sink may be a log or durable collector.

    A failed sink never interrupts the original request, but increments lost.
    A process that crashes without a terminal summary cannot prove completeness.
    Caller must serialize records or use the lock supplied here.
    """
    def __init__(self, source, session, sink, clock=time.time_ns):
        from threading import Lock
        if not TOKEN.fullmatch(source) or not TOKEN.fullmatch(session):
            raise ValueError("invalid nonsecret source/session label")
        self.source, self.session, self.sink, self.clock = source, session, sink, clock
        self.attempts = self.lost = 0
        self.lock = Lock()

    def record(self, url):
        try:
            category = request_category(url)
        except (TypeError, ValueError):
            # An unrecognized input may still represent a Fugle request.
            with self.lock:
                self.lost += 1
            return False
        if category is None:
            return False
        with self.lock:
            self.attempts += 1
            try:
                self.sink({"source": self.source, "session": self.session,
                           "sequence": self.attempts, "at_ns": self.clock(),
                           "category": category})
            except Exception:
                self.lost += 1
                return False
        return True

    def summary(self):
        with self.lock:
            return {"source": self.source, "session": self.session,
                    "attempts": self.attempts, "lost": self.lost}


def observed_peak(records, terminal_summaries, *, start_ns, end_ns,
                  clock_skew_bound_ns=0):
    """Validate event counts/continuity against independent terminal summaries.

    Caller must independently verify complete source inventory, the entire
    observation interval, terminal-count reliability, clock skew, and capture
    at every actual HTTP attempt (including redirects/transport retries).
    Never grants research capacity. Include events in the 60s lead-in to
    start_ns for a sound initial rolling window.
    """
    if (type(start_ns) is not int or type(end_ns) is not int
            or start_ns >= end_ns or type(clock_skew_bound_ns) is not int
            or clock_skew_bound_ns < 0):
        raise ValueError("invalid interval")
    expected = {}
    errors = []
    for row in terminal_summaries:
        key = (row["source"], row["session"])
        if key in expected or type(row["attempts"]) is not int or row["attempts"] < 0:
            errors.append("invalid_terminal_summary")
        expected[key] = row["attempts"]
        if row["lost"] != 0:
            errors.append("recorder_loss")
    events = list(records)
    seen = set()
    actual = Counter()
    for row in events:
        key = (row["source"], row["session"])
        seq = row["sequence"]
        if (key not in expected or type(seq) is not int or not 1 <= seq <= expected[key]
                or (*key, seq) in seen):
            errors.append("invalid_or_duplicate_sequence")
        seen.add((*key, seq))
        actual[key] += 1
        if type(row["at_ns"]) is not int or row["category"] not in CATEGORIES:
            raise ValueError("invalid event")
        if row["category"] == "other":
            errors.append("unmapped_endpoint")
    if any(actual.get(k, 0) != n for k, n in expected.items()):
        errors.append("sequence_gap")
    if not expected:
        errors.append("missing_terminal_summaries")
    # 60s on a shared timeline, plus both sides of verified clock error.
    horizon = 60 * NS + 2 * clock_skew_bound_ns
    events.sort(key=lambda x: x["at_ns"])
    def peak(category=None):
        queue = deque()
        maximum = 0
        for row in events:
            t = row["at_ns"]
            if t > end_ns:
                break
            if category is not None and row["category"] != category:
                continue
            while queue and queue[0] <= t - horizon:
                queue.popleft()
            queue.append(t)
            if t >= start_ns:
                maximum = max(maximum, len(queue))
        # Window at start is relevant even if it has no in-window arrivals.
        initial = sum(start_ns-horizon < row["at_ns"] <= start_ns
                      and (category is None or row["category"] == category)
                      for row in events)
        return max(maximum, initial)
    return {"status": "invalid_capture" if errors else "observed_only",
            "issues": sorted(set(errors)), "observed_peak_all": peak(),
            "observed_peak_by_category": {cat: peak(cat) for cat in sorted(CATEGORIES)},
            "window_ns": horizon, "allocatable_rpm": 0,
            "live_authorized": False}
