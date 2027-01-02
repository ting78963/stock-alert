"""Tiny read-only historical sample plus a separately labelled synthetic path."""
import collections
import argparse
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import uuid

from hw_decision_diagnostics_v1 import Journal, TPE, evaluate, market_context, ts


def fixture():
    days = []
    d = date(2026, 10, 1)
    while len(days) < 40:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    history = [dict(day=d, close=100+i*.5, high=107+i*.5, volume_zhang=1000)
               for i,d in enumerate(days)]
    unknown = market_context([], "2026-12-18T10:00:00+08:00")
    bars = [dict(kind="DAILY", end_at=d+"T13:30:00+08:00",
                 available_at=d+"T14:00:00+08:00", complete=True, close=p)
            for d,p in (("2026-12-16", 20000), ("2026-12-17", 20100))]
    known = market_context(bars, "2026-12-18T10:01:00+08:00", "synthetic-index", "ASSUMED")
    cases = [
        ("2026-12-18T10:00:01+08:00", history, 119.5, unknown),
        ("2026-12-18T10:01:01+08:00", history, 124, known),
        ("2026-12-21T09:01:01+08:00",
         history + [dict(day="2026-12-18",close=120,high=127,volume_zhang=1000)], 119.4, known)]
    rows = [evaluate(event_time=t, signal_id="synthetic-signal",
              signal_available_at="2026-12-18T09:59:00+08:00", account_id="DOTA",
              minute_k_cutoff=(ts(t)-timedelta(seconds=1)).isoformat(),
              minute_available_at=(ts(t)-timedelta(seconds=1)).isoformat(),
              data_basis="SYNTHETIC", input_source_ref="synthetic-fixture-v1",
              history_available_at=t[:10]+"T09:00:00+08:00",
              history=h, day=t[:10], price=p, market=m) for t,h,p,m in cases]
    # Explicit scripted producer outputs exercise journal labels only. They are
    # not inferred from old WAITs and do not affect the existing rule gates.
    def scripted(base, t, action, reason, signal="synthetic-signal"):
        return dict(base, event_time=t, signal_id=signal, action=action, reason_code=reason,
                    decision_source="PROXY", decision_version="synthetic-state-fixture-v1",
                    minute_k_cutoff=None, minute_available_at=None,
                    input_source_ref="synthetic-scripted-state-v1")
    rows.insert(1, scripted(rows[0],"2026-12-18T10:00:30+08:00","WAIT","WAIT_PULLBACK"))
    rows.insert(3, scripted(rows[1],"2026-12-18T10:01:30+08:00","WAIT","WAIT_RESTRENGTHEN"))
    rows.append(scripted(rows[-1],"2026-12-21T09:02:00+08:00","SKIP","SKIP","synthetic-excluded"))
    return rows


def historical(root, batch):
    if str(uuid.UUID(batch)) != batch:
        raise ValueError("batch identity")
    db = sqlite3.connect((root / "continuous-v1" / "cache.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    try:
        norm = root / "normalized" / batch / "inputs.json"
        meta = dict(db.execute("SELECT key,value FROM metadata"))
        raw = norm.read_bytes()
        if hashlib.sha256(raw).hexdigest() != meta["inputs_sha256"]:
            raise ValueError("input integrity")
        sessions = json.loads(raw)["sessions"]
        candidates = db.execute("""SELECT * FROM signals s WHERE kind='B' AND quality='CONSISTENT'
           AND received_at IS NOT NULL AND price IS NOT NULL AND EXISTS
           (SELECT 1 FROM minutes m WHERE m.symbol=s.symbol AND m.day>s.day AND m.conflict=0)
           ORDER BY day,recognition_at,id""").fetchall()
        for s in candidates:
            received = ts(s["received_at"]).astimezone(TPE)
            if received.date().isoformat() != s["day"] or not 9 <= received.hour < 13:
                continue
            later = []
            for m in db.execute("""SELECT day,minute,c FROM minutes WHERE symbol=? AND day>=? AND conflict=0
                                   ORDER BY day,minute""", (s["symbol"],s["day"])):
                end = ts(m["day"]+"T"+m["minute"]+":00+08:00")+timedelta(minutes=1)
                if end > received and (not later or m["day"] > s["day"]):
                    later.append((end,m["c"]))
                    if m["day"] > s["day"]:
                        break
            if not any(t.date() > received.date() for t,_ in later):
                continue
            points = [(received,s["price"],None)]
            same = next(((t,p) for t,p in later if t.date() == received.date()), None)
            if same:
                points.append((same[0],same[1],same[0].isoformat()))
            t,p = next((t,p) for t,p in later if t.date() > received.date())
            points.append((t,p,t.isoformat()))
            rows = []
            for t,p,cutoff in points:
                day = t.date().isoformat()
                expected = [d for d in sessions if d < day][-20:]
                hist = list(db.execute("""SELECT day,c,h,volume FROM daily WHERE symbol=? AND day<?
                                       ORDER BY day DESC LIMIT 20""",(s["symbol"],day)))
                hist.reverse()
                if len(expected)!=20 or [r["day"] for r in hist]!=expected:
                    history = []
                else:
                    history = [dict(day=r["day"],close=r["c"],high=r["h"],volume_zhang=r["volume"]) for r in hist]
                market = market_context([],t.isoformat())
                for account in ("DOTA","DOTB"):
                    rows.append(evaluate(event_time=t.isoformat(),signal_id=s["id"],
                        signal_available_at=received.isoformat(),account_id=account,
                        minute_k_cutoff=cutoff,minute_available_at=cutoff,
                        data_basis="EXPLORATORY_ASSUMPTION",input_source_ref=meta["inputs_sha256"],
                        history_available_at=day+"T09:00:00+08:00",history=history,day=day,price=p,market=market))
            return rows
        return []
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True, help="authorized private research root")
    parser.add_argument("--batch", required=True, help="authorized batch UUID")
    args = parser.parse_args()
    root = args.root.resolve()
    out = root / "diagnostics-v1-1"
    out.mkdir(exist_ok=True)
    result = {}
    for label, rows in (("synthetic", fixture()), ("historical", historical(root, args.batch))):
        journal = Journal(out / (label + ".sqlite3"))
        try:
            for row in rows:
                journal.append(row)
            result[label] = {"records":len(rows),
                "reasons":dict(collections.Counter(r["reason_code"] for r in rows)),
                "sources":dict(collections.Counter(r["decision_source"] for r in rows)),
                "days":len({r["event_time"][:10] for r in rows}),
                "integrity":journal.db.execute("PRAGMA integrity_check").fetchone()[0]}
        finally:
            journal.close()
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"state":"BLOCKED","error_type":type(exc).__name__}))
        raise SystemExit(1) from None
