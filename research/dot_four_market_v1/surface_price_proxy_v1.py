"""Read existing Surface prints as price proxies. Never asserts an actual fill.

The caller supplies independently observed, as-of market status. Missing
status or regular-market provenance leaves the proxy unavailable.
"""
import sqlite3
from pathlib import Path

from engine import at, cents, ts
from execution_evidence_v1 import execution_evidence, PROXY_MODEL
from governance_v1 import require


def first_observed(path, *, symbol, day, signal_id, action, decision_at,
                   cutoff, source_ref, status, phase="D0"):
    decision, cutoff = ts(decision_at), ts(cutoff)
    require(action in ("BUY", "SELL") and phase in ("D0", "OPEN") and decision <= cutoff, "proxy request")
    if phase == "OPEN" and decision >= at(day, "09:00:00"):
        return None
    if not source_ref or not status or not status.get("source_ref") or not status.get("record_id"):
        return None
    if (status.get("symbol") != symbol or status.get("day") != day
            or status.get("regular_market") is not True or status.get("halted") is not False
            or status.get("limit_locked") is not False):
        return None
    status_market, status_known = ts(status["market_at"]), ts(status["available_at"])
    if not status_market <= status_known <= cutoff:
        return None
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    db.execute("PRAGMA query_only=ON")
    try:
        rows = db.execute("""SELECT serial, revision, traded, observed, price
            FROM observations WHERE symbol=? AND day=? AND revision=0
            AND observed<=? ORDER BY observed, traded, serial""", (symbol, day, cutoff))
        for serial, revision, traded, observed, price in rows:
            market, known = ts(traded), ts(observed)
            if not (decision < market <= known <= cutoff and status_market <= market
                    and status_known <= known
                    and at(day, "09:00:00") <= market < at(day, "13:30:00")):
                continue
            if phase == "OPEN" and market != at(day, "09:00:00"):
                continue
            if phase == "D0" and not signal_id:
                return None
            cents(price)
            ref = f"{source_ref}:{symbol}:{day}:{serial}:{revision}"
            row = dict(proxy_model=PROXY_MODEL, source_ref=source_ref,
                source_record_id=ref, price_evidence_ref=ref,
                status_evidence_ref=status["source_ref"] + ":" + status["record_id"],
                sequence_evidence_ref="local-observations:first-available:" + ref,
                regular_market=True, halted=False, limit_locked=False,
                phase=phase, action=action, signal_id=signal_id, symbol=symbol, day=day,
                price=price, market_at=market, available_at=known,
                selection_basis="FIRST_LOCALLY_OBSERVED")
            return execution_evidence(row, known, cutoff)
        return None
    finally:
        db.close()
