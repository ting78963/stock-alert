"""Adapt an independently verified existing F15 trajectory artifact.

An artifact built later is not evidence that its values were available earlier.
The external manifest must attest session completeness and the OHLC endpoints.
"""
import hashlib
import json
from daily_proxy import cents, ts, local_day


def adapt_f15(raw, manifest, sessions):
    unknown={"status":"UNKNOWN"}
    if not sessions.complete or not manifest.get("evidence_ref") or manifest.get("session_complete") is not True:
        return unknown
    sha=hashlib.sha256(raw).hexdigest()
    if sha!=manifest.get("sha256") or manifest.get("price_endpoints_verified") is not True: return unknown
    try:
        obj=json.loads(raw); ident=obj["identity"]; day=ident["date"]; symbol=ident["stock_id"]
        if obj["schema"]!="f15_trajectory_v1" or day not in sessions.rows: return unknown
        op,cl=sessions.rows[day]; known=ts(manifest["available_at"])
        if known<cl or known<ts(obj["built_at_taipei"]): return unknown
        rows=obj["trajectory_raw_1m"]
        opens=[r for r in rows if r["minute"]==manifest["open_minute"]]
        closes=[r for r in rows if r["minute"]==manifest["close_minute"]]
        if len(opens)!=1 or len(closes)!=1: return unknown
        bar=dict(symbol=symbol,day=day,open_cents=cents(opens[0]["open"]),
            close_cents=cents(closes[0]["close"]),open_available_at=known,close_available_at=known,
            complete=True,source_evidence=dict(sha256=sha,manifest=manifest["evidence_ref"]))
        evidence=dict(id="f15-daily:"+sha,kind="daily_bar",symbol=symbol,event_time=cl,
            available_at=known,complete=True,source_evidence=bar["source_evidence"])
        return dict(status="ADAPTED",bar=bar,evidence=evidence)
    except (KeyError,TypeError,ValueError,OverflowError):
        return unknown

