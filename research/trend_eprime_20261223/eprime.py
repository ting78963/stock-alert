"""Independent E′ research grammar. No network or production imports."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import combinations

VERSION = "eprime-1.0"
SERIES = ("price", "extra", "large", "medium", "small")
STEP = timedelta(minutes=5)


@dataclass(frozen=True)
class Point:
    market_at: datetime
    available_at: datetime
    value: Decimal | None
    quality: str = "verified"
    source_market_at: datetime | None = None
    source_available_at: datetime | None = None

    def __post_init__(self):
        for t in (self.market_at, self.available_at, self.source_market_at, self.source_available_at):
            if t is not None and t.utcoffset() is None:
                raise ValueError("timezone required")
        if self.available_at < self.market_at:
            raise ValueError("availability precedes observation")
        if (self.source_market_at and self.source_available_at
            and self.source_available_at < self.source_market_at):
            raise ValueError("source availability precedes market time")
        if self.value is not None and not self.value.is_finite():
            raise ValueError("non-finite value")


class Grammar:
    """Runs are adjacent strictly signed changes. A flat/opposite step pauses a run.

    The first point anchors the sequence. A resumed run is recurrent only after
    a prior run in that direction. Frontiers are emitted at the crossing point.
    """
    def __init__(self):
        self.prev = self.anchor = self.hi = self.lo = None
        self.runs = {s: None for s in (1, -1)}
        self.active = 0
        self._run_extreme = {}
        self.direction_seen = set()
        self.local_seen = set()
        self.global_seen = set()
        self.gap = False
        self.ever_started = False
        self.dependency_at = None
        self.recurrent = False
        self.local_hit = self.global_hit = False

    def push(self, p, *, causal=True):
        events = []
        if self.prev is not None and p.market_at - self.prev.market_at != STEP:
            raise ValueError("supply explicit missing five-minute points")
        usable = p.value is not None and (p.quality in ("verified", "reconciled", "sampled_price")
                                          or (not causal and p.quality == "reconstructed"))
        if causal and p.available_at > p.market_at:
            usable = False
        dependency = p.market_at if causal else p.available_at
        self.dependency_at = max(self.dependency_at or dependency, dependency)

        def emit(kind, direction, **extra):
            events.append(dict(kind=kind, direction=direction, market_at=p.market_at.isoformat(),
                               available_at=self.dependency_at.isoformat(), **extra))

        if not usable:
            self.gap = True
            self.prev = p
            self.hi = self.lo = None
            self.runs = {1: None, -1: None}
            self._run_extreme = {}
            self.active = 0
            self.recurrent = self.local_hit = self.global_hit = False
            return self.snapshot("unknown", 0, events)
        if self.hi is None:
            if self.anchor is None:
                self.anchor = p.value
            self.hi = self.lo = p.value
            self.prev = p
            self.ever_started = True
            return self.snapshot("unconfirmed", 0, events)
        delta = p.value - self.prev.value
        sign = (delta > 0) - (delta < 0)
        if self.active and sign != self.active:
            emit("pause", self.active)
            self.runs[self.active] = self._run_extreme[self.active]
            self.active = 0
            self.recurrent = self.local_hit = self.global_hit = False
        if sign:
            if (not self.gap and p.value > self.anchor and 1 not in self.direction_seen):
                self.direction_seen.add(1)
                emit("direction", 1)
            if (not self.gap and p.value < self.anchor and -1 not in self.direction_seen):
                self.direction_seen.add(-1)
                emit("direction", -1)
            if self.active != sign:
                self.recurrent = self.runs[sign] is not None
                self.local_hit = self.global_hit = False
                self.active = sign
                emit("generation", sign)
                if self.recurrent:
                    emit("recurrence", sign)
            previous_run = self.runs[sign]
            if self.recurrent:
                if not self.local_hit and sign * (p.value - previous_run) > 0:
                    emit("frontier", sign, scale="local", level=str(previous_run))
                    self.local_hit = True
                    self.local_seen.add(sign)
                extreme = self.hi if sign == 1 else self.lo
                if not self.gap and not self.global_hit and sign * (p.value - extreme) > 0:
                    emit("frontier", sign, scale="global", level=str(extreme))
                    self.global_hit = True
                    self.global_seen.add(sign)
            # Save the current run's extreme. While active, the prior run
            # threshold must remain frozen until the next same-direction run.
            self._run_extreme[sign] = p.value
        # Commit completed runs only after the active run ends.
        self.hi = max(self.hi, p.value)
        self.lo = min(self.lo, p.value)
        self.prev = p
        return self.snapshot("pushing" if sign else "paused", sign, events)

    def snapshot(self, state, push, events):
        return dict(state=state, push=push, recurrent=self.recurrent,
                    direction_seen=sorted(self.direction_seen),
                    local_seen=sorted(self.local_seen), global_seen=sorted(self.global_seen),
                    global_uncertain=self.gap, events=events)


def replay(points, *, causal=True):
    g = Grammar()
    return [g.push(p, causal=causal) for p in points]


def relations(states):
    """Pairwise descriptions only. No voting or predictive labels."""
    out = {}
    for a, b in combinations(SERIES, 2):
        x, y = states[a], states[b]
        def relation(left, right):
            if left is None or right is None:
                return "unknown"
            if len(left) > 1 or len(right) > 1:
                return "bidirectional"
            if not left or not right:
                return "unconfirmed"
            return "consistent" if left == right else "divergent"
        def field(s, key, uncertain=False):
            return None if s["state"] == "unknown" or (uncertain and s["global_uncertain"]) else set(s[key])
        out[a + ":" + b] = {
            "historical": relation(field(x, "direction_seen", True), field(y, "direction_seen", True)),
            "current": relation(None if x["state"] == "unknown" else {x["push"]} if x["push"] else set(),
                                None if y["state"] == "unknown" else {y["push"]} if y["push"] else set()),
            "local": relation(field(x, "local_seen"), field(y, "local_seen")),
            "global": relation(field(x, "global_seen", True), field(y, "global_seen", True)),
            "states": [x["state"], y["state"]]}
    for s in SERIES:
        x = states[s]
        local, global_ = set(x["local_seen"]), set(x["global_seen"])
        out[s + ":scales"] = {
            "local_vs_global": ("unknown" if x["state"] == "unknown" or x["global_uncertain"]
                                else "unconfirmed" if not local and not global_
                                else "consistent" if local == global_ else "divergent"),
            "local_directions": sorted(local), "global_directions": sorted(global_)}
    return out

