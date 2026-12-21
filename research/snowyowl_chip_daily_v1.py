"""Optional, bounded after-hours SnowyOwl snapshot synchronization.

This module is called from the worker's existing maintenance loop. It creates
no thread, schedule, database, or network client at import time. Every failure
is contained by the caller; the main scanner and signal paths never depend on
this module or its database table.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import time
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from research.snowyowl_chip_artifact_transport_v1 import pull_provider_artifact_and_sync
from research.snowyowl_chip_sync_v1 import read_latest_for_day

TPE = ZoneInfo("Asia/Taipei")
DEFAULT_DB = Path("/var/data/stock-alert/shared_history_stage_v1.sqlite3")
DEFAULT_F10_DB = Path("/var/data/stock-alert/f10_baseline_v1.sqlite3")
MAX_ATTEMPTS = 3
RETRY_SECONDS = 300


class ChipMaintenanceError(RuntimeError):
    pass


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".pending")
    temp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    temp.replace(path)


def _load_state(path: Path, day: str) -> dict:
    if not path.exists():
        return {"day": day, "attempts": 0, "update_status": "pending",
                "report_status": "pending", "calendar_attempts": 0}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise ChipMaintenanceError("state_unreadable") from exc
    if not isinstance(state, dict) or not isinstance(state.get("day"), str):
        raise ChipMaintenanceError("state_schema_invalid")
    if state["day"] > day:
        raise ChipMaintenanceError("state_from_future_date")
    if state["day"] != day:
        return {"day": day, "attempts": 0, "update_status": "pending",
                "report_status": "pending", "calendar_attempts": 0}
    if state.get("update_status") not in {"pending", "running", "done", "failed", "closed", "calendar_unknown"}:
        raise ChipMaintenanceError("state_status_invalid")
    if state.get("report_status") not in {"pending", "attempted", "sent", "failed", "skipped"}:
        raise ChipMaintenanceError("report_state_invalid")
    return state


def build_flex(day: str, status: str, summary: dict | None = None) -> dict:
    summary = summary or {}
    metrics = summary.get("f10_coverage") or {}
    valid = metrics.get("valid") or {}
    total = int(metrics.get("symbols") or 0)
    rows = [
        ("F10 股票", f"{total:,} 檔" if total else "無法讀取"),
        ("1 日資料", f"{int(valid.get('concentration_1d', 0)):,} / {total:,}" if total else "—"),
        ("3 日資料", f"{int(valid.get('concentration_3d', 0)):,} / {total:,}" if total else "—"),
        ("5 日資料", f"{int(valid.get('concentration_5d', 0)):,} / {total:,}" if total else "—"),
        ("資料狀態", status),
    ]
    text = lambda value, size="sm", color="#34475B", weight="regular": {
        "type": "text", "text": str(value), "size": size, "color": color,
        "weight": weight, "wrap": True,
    }
    contents = [text("籌碼集中度每日維護", "lg", "#FFFFFF", "bold"),
                text(day + "｜盤後資料", "xs", "#D5E2F0")]
    header = {"type": "box", "layout": "vertical", "backgroundColor": "#193B63",
              "paddingAll": "16px", "contents": contents}
    body_rows = []
    for label, value in rows:
        body_rows.append({"type": "box", "layout": "horizontal", "contents": [
            {"type": "text", "text": label, "size": "sm", "color": "#617086", "flex": 3},
            {"type": "text", "text": value, "size": "sm", "color": "#26384D", "weight": "bold", "align": "end", "flex": 2},
        ]})
    card = {"type": "bubble", "size": "kilo", "header": header,
            "body": {"type": "box", "layout": "vertical", "spacing": "md",
                     "paddingAll": "16px", "contents": body_rows}}
    return {"type": "flex", "altText": f"{day} 籌碼集中度維護：{status}", "contents": card}


def send_flex(card: dict, environ=None, sender=urlopen) -> None:
    env = os.environ if environ is None else environ
    token = (env.get("LINE_CHANNEL_ACCESS_TOKEN", "") or env.get("LINE_TOKEN", "")).strip()
    destination = env.get("LINE_TO_ID", "").strip()
    if not token or not destination:
        raise ChipMaintenanceError("line_configuration_missing")
    if card.get("type") != "flex":
        raise ChipMaintenanceError("invalid_flex_payload")
    import uuid
    payload = json.dumps({"to": destination, "messages": [card]}, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    retry = str(uuid.uuid5(uuid.NAMESPACE_URL,
                           "snowyowl-chip-maintenance:" + card.get("altText", "")))
    request = Request(
        "https://api.line.me/v2/bot/message/push", data=payload, method="POST",
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                 "X-Line-Retry-Key": retry},
    )
    try:
        with sender(request, timeout=10) as response:
            if response.status != 200:
                raise ChipMaintenanceError("line_http_failure")
    except ChipMaintenanceError:
        raise
    except Exception as exc:
        code = getattr(exc, "code", None)
        print(f"[MARKET DATA LINE] failure type={type(exc).__name__} http_status={code if isinstance(code, int) else '-'}", flush=True)
        raise ChipMaintenanceError("line_transport_failure") from None
    try:
        from money_flow_extra_receipt_v1 import capture_report
        report_type="chip_revenue_maintenance" if "籌碼與基本面資料維護" in card.get("altText", "") else "chip_maintenance"
        capture_report(report_type=report_type,day=card.get("altText", "")[:10],retry=retry,messages=[card])
    except Exception:
        print("[MONEY FLOW RECEIPT FAIL] market data adapter",flush=True)


def daily_tick(now: datetime | None = None, *, state_path: str | Path,
               db_path: str | Path = DEFAULT_DB,
               f10_db_path: str | Path = DEFAULT_F10_DB,
               environ=None, is_trading_day=None, puller=None, sender=None,
               clock=time.time) -> str:
    """Advance one bounded maintenance step; no scanner result is coupled to it."""
    now = now or datetime.now(TPE)
    if now.tzinfo is None:
        raise ChipMaintenanceError("timezone_required")
    local = now.astimezone(TPE)
    if (local.hour, local.minute) < (21, 0):
        return "not_due"
    day = local.date().isoformat()
    state_file = Path(state_path)
    state = _load_state(state_file, day)
    if state.get("update_status") == "closed":
        return "closed"
    if state.get("update_status") == "calendar_unknown":
        return "calendar_unknown"
    if state.get("update_status") == "done":
        if state.get("report_status") != "pending":
            return "already_done"
    if state.get("update_status") == "failed" and state.get("report_status") != "pending":
        return "already_finalized"
    if (int(state.get("calendar_attempts", 0)) > 0
            and int(state.get("next_attempt_at", 0)) > int(clock())):
        return "retry_wait"
    needs_update = state.get("update_status") not in {"done", "failed"}
    if needs_update:
        if is_trading_day is None:
            raise ChipMaintenanceError("calendar_callback_required")
        try:
            open_day = bool(is_trading_day(local.date()))
        except Exception:
            checks = int(state.get("calendar_attempts", 0)) + 1
            state.update(day=day, calendar_attempts=checks)
            if checks >= MAX_ATTEMPTS:
                state["update_status"] = "calendar_unknown"
                _atomic_json(state_file, state)
                return "calendar_unknown"
            state["next_attempt_at"] = int(clock()) + RETRY_SECONDS
            _atomic_json(state_file, state)
            return "calendar_retry"
        if not open_day:
            state.update(day=day, update_status="closed", report_status="skipped")
            _atomic_json(state_file, state)
            return "closed"
    if int(state.get("next_attempt_at", 0)) > int(clock()):
        return "retry_wait"
    if state.get("update_status") == "done":
        result = state.get("summary")
    elif state.get("update_status") == "failed":
        result = None
    elif int(state.get("attempts", 0)) >= MAX_ATTEMPTS:
        state.update(update_status="failed", next_attempt_at=0)
        _atomic_json(state_file, state)
        result = None
    else:
        attempts = int(state.get("attempts", 0)) + 1
        state.update(day=day, attempts=attempts, update_status="running")
        state.pop("next_attempt_at", None)
        _atomic_json(state_file, state)
        env = os.environ if environ is None else environ
        token = (env.get("SNOWYOWL_GITHUB_TOKEN", "") or "").strip()
        if not token:
            error = "github_token_missing"
            result = None
        else:
            pull = puller or pull_provider_artifact_and_sync
            try:
                result = pull(
                    db_path, f10_db_path,
                    env.get("SNOWYOWL_ARTIFACT_REPO", "ting78963/snowyowl-chip-probe-test"),
                    env.get("SNOWYOWL_ARTIFACT_NAME", "snowyowl-chip-daily-v1"),
                    token, day,
                    branch=env.get("SNOWYOWL_ARTIFACT_BRANCH", "main"), timeout=20,
                )
                error = None
            except Exception:
                error = "artifact_or_database_update_failed"
                result = None
        if result is not None:
            state.update(update_status="done", report_status="pending",
                         updated_at=local.isoformat(), summary=result)
            state.pop("next_attempt_at", None)
            _atomic_json(state_file, state)
        else:
            state.update(update_status="pending" if attempts < MAX_ATTEMPTS else "failed",
                         last_error=error)
            if attempts < MAX_ATTEMPTS:
                state["next_attempt_at"] = int(clock()) + RETRY_SECONDS
            _atomic_json(state_file, state)
            if attempts < MAX_ATTEMPTS:
                return "update_retry"

    # The report is separate from the existing market/FLEX and signal senders.
    # Persist ATTEMPTED before HTTP: after an ambiguous LINE timeout we prefer a
    # missed maintenance report to a duplicate; the data sync remains complete.
    state = _load_state(state_file, day)
    if state.get("report_status") != "pending":
        return "update_failed_report_already_attempted" if state.get("update_status") == "failed" else "already_done"
    status = "已更新" if state.get("update_status") == "done" else "資料未取得"
    state["report_status"] = "attempted"
    _atomic_json(state_file, state)
    card = build_flex(day, status, state.get("summary"))
    try:
        send = sender or send_flex
        response = send(card) if sender is not None else send(card, environ=environ)
        if response is False:
            raise ChipMaintenanceError("line_sender_failure")
    except Exception:
        state["report_status"] = "failed"
        _atomic_json(state_file, state)
        return "report_failed"
    state["report_status"] = "sent"
    _atomic_json(state_file, state)
    return "updated_and_reported" if state.get("update_status") == "done" else "failed_and_reported"


def enabled_worker_tick(now=None, *, worker_globals=None) -> str:
    """Best-effort optional hook; sanitized exceptions never escape to worker."""
    env = os.environ
    if env.get("SNOWYOWL_CHIP_SYNC_ENABLED", "0").strip() != "1":
        return "disabled"
    if worker_globals is None:
        return "unconfigured"
    try:
        result = daily_tick(
            now, state_path=Path(worker_globals["STATE_ROOT"]) / "daily_maintenance_state" / "chip_concentration_state.json",
            db_path=DEFAULT_DB, f10_db_path=DEFAULT_F10_DB,
            is_trading_day=worker_globals["is_scheduled_open"],
        )
        if result not in {"not_due", "disabled", "closed", "retry_wait", "already_done", "report_pending"}:
            print(f"[CHIP MAINT] status={result}", flush=True)
        return result
    except Exception as exc:
        print(f"[CHIP MAINT] isolated failure type={type(exc).__name__}", flush=True)
        return "isolated_failure"
