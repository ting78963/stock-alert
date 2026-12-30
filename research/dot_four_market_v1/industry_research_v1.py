"""Append-only industry research. No orders, model calls or production writes."""
import json
import sqlite3
from datetime import datetime, timedelta
from engine import TZ, at, ts, canon, digest
from governance_v1 import require, utcnow, session_window

HORIZONS = (3, 7, 15)
OWNERS = ("A2", "B2")
TRIGGERS = ("NEW_EVENT", "SOURCE_REVISION", "INVALIDATION", "MATURE_SCORE")


class IndustryJournal:
    def __init__(self, path, owner, timeline, clock=utcnow):
        require(owner in (*OWNERS, "OBJECTIVE") and timeline in ("FORWARD", "HISTORICAL"), "scope")
        self.owner, self.timeline, self.clock = owner, timeline, clock
        self.db = sqlite3.connect(path, timeout=15)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS records (
          seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, id TEXT NOT NULL,
          recorded_at TEXT NOT NULL, available_at TEXT NOT NULL, body TEXT NOT NULL,
          sha256 TEXT NOT NULL, UNIQUE(kind,id));
        CREATE TRIGGER IF NOT EXISTS rec_u BEFORE UPDATE ON records BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS rec_d BEFORE DELETE ON records BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS cfg_u BEFORE UPDATE ON config BEGIN SELECT RAISE(ABORT,'append only'); END;
        CREATE TRIGGER IF NOT EXISTS cfg_d BEFORE DELETE ON config BEGIN SELECT RAISE(ABORT,'append only'); END;
        """)
        for key, value in (("owner", owner), ("timeline", timeline)):
            self.db.execute("INSERT OR IGNORE INTO config VALUES (?,?)", (key, value))
            require(self.db.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()[0] == value,
                    "journal scope mismatch")
        self.db.commit()

    def close(self):
        self.db.close()

    def _put(self, kind, key, body, available_at):
        available_at, now = ts(available_at), ts(self.clock())
        require(available_at <= now and key, "future or missing record")
        raw = canon(body)
        old = self.db.execute("SELECT body,available_at FROM records WHERE kind=? AND id=?", (kind,key)).fetchone()
        if old:
            require(old == (raw, available_at), "immutable conflict")
            return digest(body)
        self.db.execute("INSERT INTO records(kind,id,recorded_at,available_at,body,sha256) VALUES (?,?,?,?,?,?)",
                        (kind,key,now,available_at,raw,digest(body)))
        self.db.commit()
        return digest(body)

    def claim(self, kind, key, body, available_at):
        now=ts(self.clock()); available_at=ts(available_at)
        require(available_at<=now, "future claim")
        try:
            self.db.execute("INSERT INTO records(kind,id,recorded_at,available_at,body,sha256) VALUES (?,?,?,?,?,?)",
                (kind,key,now,available_at,canon(body),digest(body)))
            self.db.commit()
        except sqlite3.IntegrityError:
            self.db.rollback()
            raise ValueError("attempt already claimed") from None

    def get(self, kind, key, asof):
        row = self.db.execute("SELECT body,sha256 FROM records WHERE kind=? AND id=? AND available_at<=? AND recorded_at<=?",
                              (kind,key,ts(asof),ts(asof))).fetchone()
        require(row, "record not available at decision time")
        body = json.loads(row[0])
        require(digest(body) == row[1], "record hash")
        return body

    def objective(self, item):
        require(self.owner == "OBJECTIVE", "objective scope")
        require(all(item.get(k) for k in ("id","version","source","available_at","kind","symbols","expiry")),
                "source and version required")
        require(item["kind"] in ("MAP","EVENT","BRIEF","METRICS"), "objective kind")
        require(ts(item["expiry"]) > ts(item["available_at"]), "expiry")
        if item["kind"] == "MAP":
            require(isinstance(item.get("primary"), list) and isinstance(item.get("secondary"), list)
                    and "purity" in item, "multi-label map")
        return self._put("objective", item["id"]+":"+item["version"], item, item["available_at"])

    def register(self, h, objective):
        require(self.owner in OWNERS and objective.owner == "OBJECTIVE" and objective.timeline == self.timeline,
                "research scope")
        require(h.get("owner") == self.owner and h.get("trigger") in TRIGGERS, "owner or trigger")
        require(all(h.get(k) for k in ("id","version","symbol","snapshot","prediction","invalidates","counterexample",
                                      "metric","sessions","strategy_version","scope")), "hypothesis fields")
        require(h["scope"] in ("PUBLIC","BRIEF") and h["metric"] == "return_pct" and isinstance(h["prediction"], dict)
                and set(h["prediction"]) == {"low","high"} and h["prediction"]["low"] <= h["prediction"]["high"],
                "predeclared forecast interval")
        days = h["sessions"]
        require(len(days) == 16 and session_window(days), "D0 through D15 trading calendar")
        now = ts(self.clock())
        require(now < at(days[0], "13:30:00"), "register before D0 close")
        snap = objective.get("objective", h["snapshot"], now)
        require(h["symbol"] in snap["symbols"] and ts(snap["expiry"]) > now, "expired or unrelated snapshot")
        require(ts(snap["available_at"]) <= now, "future snapshot")
        return self._put("hypothesis", h["id"], dict(h, snapshot_sha256=digest(snap)), now)

    def score(self, hid, horizon, evidence, attribution):
        require(self.owner in OWNERS and horizon in HORIZONS and attribution, "score fields")
        now = ts(self.clock())
        h = self.get("hypothesis", hid, now)
        day = h["sessions"][horizon]
        require(now >= at(day, "13:30:00"), "horizon not mature")
        require(evidence.get("day") == day and evidence.get("symbol") == h["symbol"]
                and evidence.get("source") and evidence.get("version") and evidence.get("available_at")
                and ts(evidence["available_at"]) >= at(day,"13:30:00")
                and ts(evidence["available_at"]) <= now and type(evidence.get("return_pct")) in (int,float),
                "mature sourced evidence required")
        import math
        value = evidence["return_pct"]
        require(math.isfinite(value), "invalid return")
        p = h["prediction"]
        result = dict(hid=hid, horizon=horizon, primary=horizon==7, evidence=evidence,
                      hit=p["low"] <= value <= p["high"], attribution=attribution,
                      hypothesis_sha256=digest(h), grade="E0" if self.timeline=="FORWARD" else "E1")
        return self._put("score", hid+":"+str(horizon), result, now)

    def baseline(self, decision_id, signal_id, decision, asof):
        require(self.owner in OWNERS and signal_id and decision, "baseline required")
        require(ts(asof) <= ts(self.clock()), "future decision")
        return self._put("baseline", decision_id, dict(signal_id=signal_id, decision=decision, asof=ts(asof)), asof)

    def enriched(self, decision_id, snapshot_key, proposal, objective, asof, risk_check):
        require(self.owner in OWNERS and objective.owner=="OBJECTIVE" and objective.timeline==self.timeline, "scope")
        base = self.get("baseline", decision_id, asof)
        snap = objective.get("objective", snapshot_key, asof)
        require(ts(snap["expiry"]) > ts(asof), "expired snapshot")
        require(base["decision"].get("symbol") in snap["symbols"]
                and proposal.get("symbol")==base["decision"].get("symbol"), "unrelated industry evidence")
        require(self.owner=="A2" or proposal == base["decision"], "DOTB strategy unchanged")
        require(risk_check(base["signal_id"], proposal), "risk veto")
        require(proposal.get("signal_id") == base["signal_id"], "no new candidate")
        return self._put("enriched", decision_id, dict(baseline_sha256=digest(base),
            snapshot_sha256=digest(snap), proposal=proposal, counterfactual="REFERENCE_ONLY"), asof)

    def share_week(self, hid, horizon, week_end, scope):
        now = ts(self.clock())
        require(self.owner in OWNERS and scope in ("PUBLIC","BRIEF"), "share scope")
        end = datetime.fromisoformat(at(week_end,"23:59:59")).astimezone(TZ)
        require(end.weekday()==6 and now > ts(end + timedelta(seconds=1)), "weekly batch not closed")
        h = self.get("hypothesis", hid, now)
        s = self.get("score", hid+":"+str(horizon), now)
        require(ts(h["registered_at"]) <= ts(end) if h.get("registered_at") else True, "week")
        require(scope == h.get("scope","BRIEF"), "brief scope")
        require(ts(end - timedelta(days=6)) <= self.get_record_time("score",hid+":"+str(horizon)) <= ts(end), "score outside batch")
        body = dict(owner=self.owner,timeline=self.timeline,hid=hid,horizon=horizon,week_end=week_end,
                    scope=scope,hypothesis=h,score=s)
        return dict(body=body, sha256=digest(body))

    def get_record_time(self, kind, key):
        return self.db.execute("SELECT recorded_at FROM records WHERE kind=? AND id=?", (kind,key)).fetchone()[0]

    def receive_week(self, package):
        b = package["body"]
        require(self.owner in OWNERS and b["owner"] in OWNERS and b["owner"] != self.owner
                and b["timeline"] == self.timeline and digest(b)==package["sha256"], "share identity")
        end = at(b["week_end"],"23:59:59")
        require(datetime.fromisoformat(b["week_end"]).weekday()==6 and ts(self.clock()) > ts(end), "batch not closed")
        require(b["scope"] == b["hypothesis"].get("scope","BRIEF"), "scope mismatch")
        return self._put("shared", package["sha256"], b, self.clock())


def breadth(events, universe, *, asof, coverage):
    """Inputs are already as-of snapshots; unknowns remain in denominators."""
    seen = set()
    unique = []
    for e in events:
        require(e.get("id") and e.get("available_at") and ts(e["available_at"]) <= ts(asof), "event time")
        if e["id"] not in seen:
            seen.add(e["id"]); unique.append(e)
    members = {}
    for r in universe:
        require(r.get("symbol") and r.get("available_at") and ts(r["available_at"]) <= ts(asof), "universe time")
        require(r["symbol"] not in members, "duplicate member")
        members[r["symbol"]] = r
    known = [r for r in members.values() if r.get("above20") is not None]
    amounts = [r for r in members.values() if type(r.get("turnover")) in (int,float) and r["turnover"] >= 0]
    total = sum(r["turnover"] for r in amounts)
    group = [r for r in amounts if r.get("member") is True]
    return dict(coverage=coverage or "UNKNOWN", all_events=len(unique),
        group_events=sum(e.get("member") is True for e in unique),
        unknown_events=sum(e.get("member") is None for e in unique),
        event_share=sum(e.get("member") is True for e in unique)/len(unique) if unique else None,
        members=len(members), ma_coverage=len(known),
        above20_share=sum(r["above20"] is True for r in known)/len(known) if known else None,
        turnover_coverage=len(amounts), turnover_share=sum(r["turnover"] for r in group)/total if total else None)

def research_once(journal, objective, snapshot_key, trigger, version, usage_path, *,
                  reserve_tokens, quota=None, runner=None):
    """Explicit opt-in. Claim before launch; an uncertain attempt is never retried."""
    require(journal.owner in OWNERS and objective.owner == "OBJECTIVE"
            and journal.timeline == objective.timeline and trigger in TRIGGERS and version, "research scope")
    now = ts(journal.clock())
    snap = objective.get("objective", snapshot_key, now)
    require(ts(snap["expiry"]) > now, "expired snapshot")
    key = digest([journal.owner, journal.timeline, snapshot_key, trigger, version])
    require(not journal.db.execute("SELECT 1 FROM records WHERE kind='attempt' AND id=?", (key,)).fetchone(),
            "research already attempted")
    journal.claim("attempt", key, dict(snapshot=snapshot_key, trigger=trigger, version=version), now)
    if runner is None:
        from ai_research_runner_v1 import run as runner
    context = dict(account=journal.owner, timeline=journal.timeline, event_id=key, available_at=now,
                   task="INDUSTRY_RESEARCH", snapshot=snap, trigger=trigger,
                   instruction="Propose a falsifiable forecast, invalidation and counterexample. "
                               "Return decision, reason, evidence and uncertainties. No orders.")
    result = runner(context, "industry", usage_path, reserve_tokens=reserve_tokens, quota=quota)
    journal._put("proposal", key, dict(result=result, context_sha256=digest(context)), journal.clock())
    return result
