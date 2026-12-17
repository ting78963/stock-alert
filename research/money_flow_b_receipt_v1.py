"""Read an already persisted B notifier v3 success record without regenerating FLEX.
No HTTP, no production file writes. The caller supplies an actual acquisition time.
"""
from datetime import date, datetime, time, timezone
import re
import uuid
from money_flow_signal_archive_v1 import TPE, stamp

def _local_time(day, value):
    if not isinstance(value,str):
        raise ValueError("missing recognition timestamp")
    t = time.fromisoformat(value)
    return datetime.combine(date.fromisoformat(day),t, tzinfo=TPE) if t.tzinfo is None else datetime.combine(date.fromisoformat(day),t)

def capture_b_success(archive, event, *, received_at=None):
    cls=event.get("signal_class")
    if cls not in {"A","B","C","P1"} or event.get("schema") != ("b_signal_event_v2" if cls=="P1" else "b_signal_event_v1"):
        raise ValueError("not a B-family event")
    if event.get("line_sent") is not True or event.get("flex_v3_sent") is not True:
        raise ValueError("not a confirmed FLEX delivery")
    day=event["date"]
    symbol=event["stock_id"]
    if not isinstance(symbol,str) or not re.fullmatch(r"[0-9A-Z]{4,8}",symbol):
        raise ValueError("invalid stock identity")
    recognition=_local_time(day,event["recognition_time"])
    live_known=_local_time(day,event["live_known_time"])
    published=stamp(event["flex_v3_sent_at_utc"])
    if not stamp(recognition)<=stamp(live_known)<=published:
        raise ValueError("publication before live recognition")
    key=event["line_retry_key"]
    raw=f"{day}|{symbol}|{cls}|{event['recognition_time']}"
    valid={str(uuid.uuid5(uuid.NAMESPACE_URL,ns+raw)) for ns in ("b-signal:","b-signal-flex-v3-migration:")}
    if key not in valid:
        raise ValueError("unverified retry identity")
    # Only allowlisted original decision-time fields; later execution or
    # trajectory outcomes are never copied into the archive decision context.
    fields=("signal_class","recognition_source","recognition_time","live_known_time","recognition_price","recognition_gain_pct","stock_name","line_indicator_snapshot_v1","line_quality_assessment_v1")
    context={k:event[k] for k in fields if k in event}
    return archive.capture(event_id="B:"+key,source="B",kind="signal",symbol=symbol,
                           signal_at=recognition,published_at=published,
                           received_at=received_at,flex=event["line_flex_v3_snapshot"],
                           trade_day=day,context=context)
