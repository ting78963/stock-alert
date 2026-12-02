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


def classify_active_runners(runners, day, quality_evaluator):
    """Evaluate only live B runners, one at a time, retaining no indicator cache."""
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
            if not minute_rows:
                bucket = "unknown"
            else:
                latest = str(minute_rows[-1].get("minute", ""))[:5]
                try:
                    quality = quality_evaluator(str(sid).zfill(4), str(day)[:10],
                                                minute_rows, latest + ":59")
                    bucket = _classify_quality(quality)
                except Exception:
                    bucket = "unknown"
            output.append({"stock_id": str(sid).zfill(4), "name": name,
                           "source": source, "bucket": bucket})
            del minute_rows
        except Exception:
            # Report-only failure is fail-open for the existing B recognition.
            output.append({"stock_id": str(sid).zfill(4), "name": str(sid),
                           "source": "未記錄", "bucket": "unknown"})
    return output


def _text(text, *, size="sm", color="#333333", weight=None, wrap=True):
    item = {"type": "text", "text": str(text), "size": size, "color": color,
            "wrap": wrap, "margin": "sm"}
    if weight:
        item["weight"] = weight
    return item


def _chunks(lines, limit=1700):
    if not lines:
        return ["0檔"]
    chunks, current = [], ""
    for line in lines:
        candidate = line if not current else current + "\n" + line
        if len(candidate) > limit and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def build_report_flex(day, report_time, cumulative_count, active, formal_signal_count):
    groups = (
        ("core", "💎 四項優勢"),
        ("general", "一般辨識中"),
        ("unknown", "資料不足／待確認"),
    )
    contents = [
        _text("🔍 B 趨勢辨識報告", size="lg", color="#173C32", weight="bold"),
        _text(f"報告日期及時間：{str(day)[:10]} {str(report_time)[:5]}", size="xs", color="#61786B"),
        _text(f"累計接收股票：{int(cumulative_count)}檔"),
        _text(f"目前正在辨識：{len(active)}檔"),
        _text(f"已發送正式訊號：{int(formal_signal_count)}檔"),
        {"type": "separator", "margin": "md"},
    ]
    for bucket, title in groups:
        rows = sorted((row for row in active if row.get("bucket") == bucket),
                      key=lambda row: row.get("stock_id", ""))
        contents.append(_text(f"{title}｜{len(rows)}檔", size="sm", color="#173C32", weight="bold"))
        lines = [f"{row.get('stock_id', '')} {row.get('name') or row.get('stock_id', '')}｜{row.get('source') or '未記錄'}"
                 for row in rows]
        contents.extend(_text(chunk, size="xs", color="#555555") for chunk in _chunks(lines))
    contents.extend([
        {"type": "separator", "margin": "md"},
        _text("尚未確認趨勢，非正式買進訊號", size="xxs", color="#83958A"),
        _text("四項優勢為盤中估算", size="xxs", color="#83958A"),
    ])
    if len(contents) > 50:
        raise ValueError("active stock list exceeds LINE Flex bubble component limit")
    return {"type": "flex", "altText": f"B 趨勢辨識報告｜{day}｜累計 {cumulative_count} 檔"[:400],
            "contents": {"type": "bubble", "size": "mega",
                         "body": {"type": "box", "layout": "vertical",
                                  "paddingAll": "lg", "spacing": "xs",
                                  "contents": contents}}}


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
        return key, milestone["retry_key"], len(state["accepted"])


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
        threshold, retry_key, cumulative = item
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
            active = classify_active_runners(runners, day, quality_evaluator)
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

