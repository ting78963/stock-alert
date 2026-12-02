"""Threshold-triggered B trend-recognition report.

This module is called only after the existing Worker has accepted a new
stock/day handoff. It reuses B Runner state and the existing quality formula;
it does not start a thread, scheduler, market-data request, or database.
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TPE = ZoneInfo("Asia/Taipei")
ENDPOINT = "https://api.line.me/v2/bot/message/push"
MAX_BUBBLE_BYTES = 30_000  # Conservative interpretation of LINE's 30 KB bubble limit.
MAX_CAROUSEL_BUBBLES = 10
_LOCK = threading.RLock()


def _day_state_path(state_root, day):
    return Path(state_root) / "b_trend_report_v1" / f"{str(day)[:10]}.json"


def _empty_state(day):
    return {"schema": "b_trend_report_v1", "date": str(day)[:10],
            "accepted": {}, "milestones": {}}


def _read_state(path, day):
    if not path.exists():
        return _empty_state(day)
    value = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(value, dict) or value.get("schema") != "b_trend_report_v1"
            or value.get("date") != str(day)[:10]
            or not isinstance(value.get("accepted"), dict)
            or not isinstance(value.get("milestones"), dict)):
        raise RuntimeError("B trend report state identity/schema mismatch")
    return value


def _write_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def is_normal_trading_time(now=None):
    now = now or datetime.now(TPE)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TPE)
    else:
        now = now.astimezone(TPE)
    # The Worker/A launch path already gates Taiwan exchange holidays. This
    # local guard prevents reports outside the intraday session without making
    # an additional calendar/API request.
    return now.weekday() < 5 and (9, 0) <= (now.hour, now.minute) < (13, 31)


def record_acceptance(state_root, day, stock_id, name, source, *, now=None,
                      seed_records=()):
    """Persist a successful new B acceptance once per stock/day.

    seed_records is a one-time reconstruction from existing Worker/F14/VCP
    persisted state, used only when the daily report ledger does not exist.
    """
    day = str(day)[:10]
    sid = str(stock_id).zfill(4)
    now = now or datetime.now(TPE)
    stamp = now.astimezone(TPE).isoformat(timespec="seconds") if now.tzinfo else now.replace(tzinfo=TPE).isoformat(timespec="seconds")
    path = _day_state_path(state_root, day)
    with _LOCK:
        fresh = not path.exists()
        state = _read_state(path, day)
        if fresh:
            for record in seed_records:
                seed_id = str(record.get("stock_id", "")).zfill(4)
                if not seed_id or seed_id == "0000" or seed_id == sid:
                    continue
                state["accepted"].setdefault(seed_id, {
                    "stock_id": seed_id,
                    "name": str(record.get("name") or seed_id),
                    "source": str(record.get("source") or "未記錄"),
                    "accepted_at": record.get("accepted_at"),
                    "evidence": str(record.get("evidence") or "legacy_persisted_state"),
                })
        if sid in state["accepted"]:
            return {"new": False, "count": len(state["accepted"]), "milestone": None}

        state["accepted"][sid] = {
            "stock_id": sid,
            "name": str(name or sid),
            "source": str(source or "未記錄"),
            "accepted_at": stamp,
            "evidence": "worker_success_response",
        }
        count = len(state["accepted"])
        milestone = None
        if count >= 10 and count % 10 == 0:
            milestone = str(count)
            status = "READY" if is_normal_trading_time(now) else "SUPPRESSED_OUTSIDE_SESSION"
            state["milestones"].setdefault(milestone, {
                "status": status, "created_at": stamp,
                "retry_key": str(uuid.uuid5(uuid.NAMESPACE_URL,
                                            f"b-trend-report-v1:{day}:{milestone}")),
            })
        _write_state(path, state)
        return {"new": True, "count": count, "milestone": milestone}


def _classify_quality(result):
    if not isinstance(result, dict) or result.get("status") != "EVALUATED":
        return "unknown"
    return "core" if result.get("core") is True else "general"


def classify_active_runners(runners, day, quality_evaluator, accepted=None):
    """Evaluate only live B runners, one at a time, retaining no indicator cache."""
    accepted = accepted if isinstance(accepted, dict) else {}
    output = []
    for sid, runner in runners:
        try:
            lock = getattr(runner, "lock", None)
            if lock is None:
                continue
            with lock:
                if getattr(runner, "retired", False) or str(runner.date)[:10] != str(day)[:10]:
                    continue
                minute_rows = [dict(row) for row in sorted(
                    runner.rows.values(), key=lambda row: str(row.get("minute", ""))
                )]
                name = str(getattr(runner, "stock_name", "") or sid)
                source = str(getattr(runner, "recognition_source", "") or "未記錄")
            receipt = accepted.get(str(sid).zfill(4), {})
            if isinstance(receipt, dict):
                name = str(receipt.get("name") or name)
                source = str(receipt.get("source") or source)
                accepted_at = receipt.get("accepted_at")
            else:
                accepted_at = None
            if not minute_rows:
                bucket = "unknown"
                change_pct = None
            else:
                latest = str(minute_rows[-1].get("minute", ""))[:5]
                try:
                    quality = quality_evaluator(str(sid).zfill(4), str(day)[:10],
                                                minute_rows, latest + ":59")
                    bucket = _classify_quality(quality)
                    change_pct = _change_pct(minute_rows, quality)
                except Exception:
                    bucket = "unknown"
                    change_pct = None
            output.append({"stock_id": str(sid).zfill(4), "name": name,
                           "source": source, "bucket": bucket,
                           "accepted_at": accepted_at,
                           "change_pct": change_pct})
            del minute_rows
        except Exception:
            # Report-only failure is fail-open for the existing B recognition.
            output.append({"stock_id": str(sid).zfill(4), "name": str(sid),
                           "source": "未記錄", "bucket": "unknown",
                           "accepted_at": None, "change_pct": None})
    return output


def _text(text, *, size="sm", color="#333333", weight=None, wrap=True, align=None):
    item = {"type": "text", "text": str(text), "size": size, "color": color,
            "wrap": wrap, "margin": "sm"}
    if weight:
        item["weight"] = weight
    if align:
        item["align"] = align
    return item


def _change_pct(minute_rows, quality):
    if not minute_rows or not isinstance(quality, dict):
        return None
    try:
        last = float(minute_rows[-1].get("close"))
        previous = float(quality.get("previous_close"))
        if last <= 0 or previous <= 0:
            return None
        return (last / previous - 1) * 100
    except (TypeError, ValueError, OverflowError):
        return None


def _display_time(value):
    if not isinstance(value, str) or not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=TPE)
        return parsed.astimezone(TPE).strftime("%H:%M")
    except (TypeError, ValueError):
        return "—"


def _received_sort_key(row):
    value = row.get("accepted_at")
    sid = str(row.get("stock_id") or "")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=TPE)
        return (0, parsed.astimezone(TPE), sid)
    except (AttributeError, TypeError, ValueError):
        return (1, datetime.max.replace(tzinfo=TPE), sid)


def _stock_row(row):
    sid = str(row.get("stock_id") or "")
    name = str(row.get("name") or sid)
    if len(name) > 2000:
        raise ValueError("stock text exceeds LINE Flex text limit")
    change = row.get("change_pct")
    if isinstance(change, (int, float)):
        pct = f"{change:+.2f}%" if change else "0.00%"
        color = "#E53935" if change > 0 else "#2E9E55" if change < 0 else "#8A8A8A"
    else:
        pct, color = "—", "#8A8A8A"
    source = str(row.get("source") or "未記錄")
    if len(source) > 2000:
        raise ValueError("stock text exceeds LINE Flex text limit")
    time_column = {"type": "box", "layout": "vertical", "width": "64px", "flex": 0,
                   "justifyContent": "center", "contents": [
                       {**_text(_display_time(row.get("accepted_at")), size="md",
                                color="#243D56", weight="bold"),
                        "wrap": False},
                   ]}
    stock_column = {"type": "box", "layout": "vertical", "flex": 1, "spacing": "xs",
                    "contents": [
                        _text(name, size="md", color="#222222", weight="bold"),
                        {**_text(f"{sid} · {source}", size="sm", color="#626873",
                                 weight="bold"), "wrap": False},
                    ]}
    right = {"type": "box", "layout": "vertical", "width": "72px", "flex": 0,
             "justifyContent": "center", "alignItems": "flex-end",
             "contents": [{**_text(pct, size="md", color=color, weight="bold", align="end"),
                           "wrap": False}]}
    return {"type": "box", "layout": "horizontal", "spacing": "md",
            "alignItems": "center", "contents": [time_column, stock_column, right]}


def _stock_column_header():
    return {"type": "box", "layout": "horizontal", "spacing": "md",
            "alignItems": "center", "contents": [
                {"type": "box", "layout": "vertical", "width": "64px", "flex": 0,
                 "contents": [_text("時間", size="xs", color="#667085", weight="bold")]},
                {"type": "box", "layout": "vertical", "flex": 1,
                 "contents": [_text("股票", size="xs", color="#667085", weight="bold")]},
                {"type": "box", "layout": "vertical", "width": "72px", "flex": 0,
                 "alignItems": "flex-end", "contents": [
                     _text("漲幅", size="xs", color="#667085", weight="bold", align="end")
                 ]},
            ]}


def _report_bubble(day, report_time, cumulative_count, core_rows, core_total,
                   general_count, unknown_count, active_count, formal_signal_count):
    header = {"type": "box", "layout": "vertical", "backgroundColor": "#243D56",
              "paddingAll": "lg", "spacing": "xs", "contents": [
        _text("◉ B TREND MONITOR", size="lg", color="#FFFFFF", weight="bold"),
        _text("趨勢辨識報告", size="sm", color="#FFFFFF"),
        {"type": "box", "layout": "horizontal", "justifyContent": "space-between",
         "alignItems": "center", "contents": [
             _text(str(day)[:10], size="sm", color="#FFFFFF"),
             _text(str(report_time)[:5], size="xxl", color="#FFFFFF", weight="bold", align="end"),
         ]},
    ]}
    stats = {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [
        _stat("累計接收", cumulative_count), _stat("辨識中", active_count),
        _stat("已發訊號", formal_signal_count, value_color="#E53935"),
    ]}
    core_section = [_text(f"💎 四項優勢｜{core_total}檔", size="sm",
                          color="#D98B13", weight="bold"), _stock_column_header()]
    if core_rows:
        for index, row in enumerate(core_rows):
            if index:
                core_section.append({"type": "separator", "color": "#D0D5DD",
                                     "margin": "sm"})
            core_section.append(_stock_row(row))
    else:
        core_section.append(_text("目前無符合四項優勢股票", size="sm", color="#888888"))
    if len(core_section) > 50:
        raise ValueError("core list exceeds Flex component limit")
    contents = [stats, {"type": "separator", "margin": "md"},
                {"type": "box", "layout": "vertical", "spacing": "sm",
                 "contents": core_section},
                _text(f"一般辨識中｜{general_count}檔", size="sm", color="#222222"),
                _text(f"資料待確認｜{unknown_count}檔", size="sm", color="#888888")]
    contents.extend([
        {"type": "separator", "margin": "md"},
        _text("個股時間為B首次接收時間", size="xxs", color="#83958A"),
        _text("四項優勢及漲幅為盤中估算", size="xxs", color="#83958A"),
    ])
    if len(contents) > 50:
        raise ValueError("report exceeds Flex bubble component limit")
    inner = {"type": "box", "layout": "vertical", "paddingAll": "lg",
             "spacing": "xs", "backgroundColor": "#FFFFFF", "contents": contents}
    bubble = {"type": "bubble", "size": "mega",
              "body": {"type": "box", "layout": "vertical",
                       "paddingAll": "none", "spacing": "none",
                       "backgroundColor": "#FFFFFF", "contents": [header, inner]}}
    bubble_bytes = len(json.dumps(bubble, ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8"))
    if bubble_bytes > MAX_BUBBLE_BYTES:
        raise ValueError("report exceeds Flex bubble byte limit")
    return bubble


def build_report_flex(day, report_time, cumulative_count, active, formal_signal_count):
    core_rows = sorted((row for row in active if row.get("bucket") == "core"),
                       key=_received_sort_key)
    general_count = sum(row.get("bucket") == "general" for row in active)
    unknown_count = sum(row.get("bucket") == "unknown" for row in active)
    common = (day, report_time, cumulative_count, len(core_rows), general_count,
              unknown_count, len(active), formal_signal_count)
    try:
        bubbles = [_report_bubble(*common[:3], core_rows, *common[3:])]
    except ValueError as exc:
        if "core list exceeds Flex component limit" not in str(exc) and \
                "report exceeds Flex bubble" not in str(exc):
            raise
        # Split only the four-advantage list, keeping all other stocks as counts.
        chunks, current = [], []
        for row in core_rows:
            candidate = current + [row]
            try:
                _report_bubble(*common[:3], candidate, *common[3:])
                current = candidate
            except ValueError as row_exc:
                if not current:
                    raise row_exc
                chunks.append(current)
                current = [row]
                _report_bubble(*common[:3], current, *common[3:])
        if current:
            chunks.append(current)
        if len(chunks) > MAX_CAROUSEL_BUBBLES:
            raise ValueError("core list exceeds Flex carousel bubble limit")
        bubbles = [_report_bubble(*common[:3], chunk, *common[3:]) for chunk in chunks]
    contents = bubbles[0] if len(bubbles) == 1 else {
        "type": "carousel", "contents": bubbles,
    }
    return {"type": "flex", "altText": f"◉ B TREND MONITOR｜{day}｜累計 {cumulative_count} 檔"[:400],
            "contents": contents}


def _stat(label, value, value_color="#243D56"):
    return {"type": "box", "layout": "vertical", "flex": 1,
            "contents": [_text(label, size="xs", color="#667085"),
                         _text(f"{int(value)}", size="xxl", color=value_color, weight="bold")]}


def send_report_flex(flex, retry_key, *, sender=None):
    if sender is not None:
        return sender(flex, retry_key)
    token = (os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
             or os.getenv("LINE_TOKEN", "").strip())
    destination = (os.getenv("LINE_TO_ID", "").strip()
                   or os.getenv("GROUP_ID", "").strip())
    if not token or not destination:
        raise RuntimeError("existing LINE credentials/destination unavailable")
    body = json.dumps({"to": destination, "messages": [flex]},
                      ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        ENDPOINT, data=body, method="POST",
        headers={"Authorization": "Bearer " + token,
                 "Content-Type": "application/json",
                 "X-Line-Retry-Key": retry_key},
    )
    with urllib.request.urlopen(request, timeout=8) as response:
        if response.status != 200:
            raise RuntimeError(f"LINE report returned HTTP {response.status}")
        return response.status


def _claim_next(path, day, now):
    with _LOCK:
        state = _read_state(path, day)
        ready = sorted((int(key), key, value) for key, value in state["milestones"].items()
                       if value.get("status") == "READY")
        if not ready:
            return None
        _, key, milestone = ready[0]
        milestone["status"] = "ATTEMPTING"
        milestone["attempted_at"] = now.astimezone(TPE).isoformat(timespec="seconds")
        _write_state(path, state)
        return key, milestone["retry_key"], len(state["accepted"]), dict(state["accepted"])


def _set_status(path, day, key, status, detail=None, now=None):
    with _LOCK:
        state = _read_state(path, day)
        row = state["milestones"].get(str(key))
        if row is None:
            return
        row["status"] = status
        row["completed_at"] = (now or datetime.now(TPE)).astimezone(TPE).isoformat(timespec="seconds")
        if detail:
            row["detail"] = str(detail)[:160]
        _write_state(path, state)


def dispatch_due_reports(state_root, day, *, now, runners, formal_signal_count,
                         quality_evaluator, line_enabled, sender=None):
    """Attempt due reports after the Worker has returned its handoff response.

    Each threshold is claimed durably before any external LINE side effect.
    Ambiguous send outcomes are retained as UNKNOWN and are never blindly resent.
    """
    day = str(day)[:10]
    path = _day_state_path(state_root, day)
    outcomes = []
    while True:
        item = _claim_next(path, day, now)
        if item is None:
            break
        threshold, retry_key, cumulative, accepted = item
        if not line_enabled:
            _set_status(path, day, threshold, "SKIPPED_LINE_DISABLED",
                        "TREND_LINE_SEND disabled", now)
            outcomes.append({"threshold": int(threshold), "status": "SKIPPED_LINE_DISABLED"})
            continue
        if not is_normal_trading_time(now):
            _set_status(path, day, threshold, "SUPPRESSED_OUTSIDE_SESSION", now=now)
            outcomes.append({"threshold": int(threshold), "status": "SUPPRESSED_OUTSIDE_SESSION"})
            continue
        try:
            active = classify_active_runners(runners, day, quality_evaluator, accepted)
            flex = build_report_flex(day, now.strftime("%H:%M:%S"), cumulative,
                                     active, formal_signal_count)
            send_report_flex(flex, retry_key, sender=sender)
            _set_status(path, day, threshold, "SENT", now=now)
            outcomes.append({"threshold": int(threshold), "status": "SENT"})
        except urllib.error.HTTPError as exc:
            _set_status(path, day, threshold, "FAILED", f"HTTP_{exc.code}", now)
            outcomes.append({"threshold": int(threshold), "status": "FAILED"})
        except Exception as exc:
            # We cannot know whether a transport exception happened before or
            # after LINE accepted the request; do not retry this milestone.
            _set_status(path, day, threshold, "UNKNOWN",
                        type(exc).__name__, now)
            outcomes.append({"threshold": int(threshold), "status": "UNKNOWN"})
    return outcomes
