"""Single, bounded after-hours maintenance coordinator for chip + revenue.

Research-only; nothing imports this from the production worker. Each data
module is attempted independently, then one summary FLEX is attempted once.
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import time
from zoneinfo import ZoneInfo

TPE = ZoneInfo("Asia/Taipei")
MAX_ATTEMPTS = 3
RETRY_SECONDS = 300


def _save_atomic(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(path.suffix + ".pending")
    pending.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    pending.replace(path)


def _initial(day: str) -> dict:
    return {"day": day, "modules": {
        "chip": {"status": "pending", "attempts": 0},
        "revenue": {"status": "pending", "attempts": 0}},
        "report_status": "pending", "calendar_attempts": 0,
        "calendar_status": "pending", "next_attempt_at": 0}


def _load(path: Path, day: str) -> dict:
    if not path.exists():
        return _initial(day)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        raise ValueError("maintenance_state_unreadable") from None
    if not isinstance(state, dict) or state.get("day") != day:
        if isinstance(state, dict) and str(state.get("day", "")) > day:
            raise ValueError("maintenance_state_future_day")
        return _initial(day)
    modules = state.get("modules")
    if not isinstance(modules, dict) or set(modules) != {"chip", "revenue"}:
        raise ValueError("maintenance_state_schema_invalid")
    if state.get("report_status") not in {"pending", "attempted", "sent", "failed", "skipped"}:
        raise ValueError("maintenance_report_state_invalid")
    for item in modules.values():
        if not isinstance(item, dict) or item.get("status") not in {"pending", "done", "failed", "closed"}:
            raise ValueError("maintenance_module_state_invalid")
    return state


def build_flex(day: str, chip_status: str, chip_summary: dict | None,
               revenue_status: str, revenue_summary: dict | None) -> dict:
    """Create one compact maintenance card; only counts, no per-stock values."""
    chip_summary = chip_summary or {}
    revenue_summary = revenue_summary or {}
    coverage = chip_summary.get("f10_coverage") or {}
    valid = coverage.get("valid") or {}
    chip_total = int(coverage.get("symbols") or 0)
    revenue_total = int(revenue_summary.get("symbols") or 0)
    revenue_ready = int(revenue_summary.get("updated") or 0)
    revenue_pending = int(revenue_summary.get("pending") or 0)
    revenue_failed = int(revenue_summary.get("failed_count") or 0)
    revenue_display = revenue_status
    if revenue_summary.get("status") == "PARTIAL" or revenue_pending or revenue_failed:
        revenue_display = "部分更新"

    def text(value, size="sm", color="#34475B", weight="regular"):
        return {"type": "text", "text": str(value), "size": size,
                "color": color, "weight": weight, "wrap": True}

    header = {"type": "box", "layout": "vertical", "backgroundColor": "#193B63",
              "paddingAll": "16px", "contents": [
                  text("盤後資料維護", "lg", "#FFFFFF", "bold"),
                  text(day + "｜資料同步摘要", "xs", "#D5E2F0")]}
    body = [text("籌碼集中度（SnowyOwl）", "md", "#26384D", "bold"),
            text(f"狀態：{chip_status}｜F10 {chip_total:,} 檔" if chip_total else f"狀態：{chip_status}｜F10 —"),
            text("1／3／5日有效資料：" + (f"{int(valid.get('concentration_1d', 0)):,}／"
                 f"{int(valid.get('concentration_3d', 0)):,}／{int(valid.get('concentration_5d', 0)):,} 檔"
                 if chip_total else "—")),
            {"type": "separator", "margin": "md"},
            text("月營收（資料來源：FinMind）", "md", "#26384D", "bold"),
            text(f"狀態：{revenue_display}｜已更新 {revenue_ready:,}／{revenue_total:,} 檔"),
            text(f"待更新：{revenue_pending:,} 檔｜目標月份：{revenue_summary.get('target_period', '—')}")]
    return {"type": "flex", "altText": f"{day} 盤後資料維護摘要",
            "contents": {"type": "bubble", "size": "kilo", "header": header,
                         "body": {"type": "box", "layout": "vertical", "spacing": "md",
                                  "paddingAll": "16px", "contents": body}}}


def daily_tick(now: datetime, *, state_path, is_trading_day,
               chip_update, revenue_update, sender, clock=time.time) -> str:
    """One maintenance step. Failures are isolated; caller's scanner is untouched."""
    if now.tzinfo is None:
        return "timezone_unknown"
    local = now.astimezone(TPE)
    if (local.hour, local.minute) < (21, 0):
        return "not_due"
    day = local.date().isoformat()
    path = Path(state_path)
    try:
        state = _load(path, day)
    except Exception:
        return "state_error_isolated"
    if state["report_status"] != "pending":
        return "already_finalized"
    if int(state.get("next_attempt_at", 0)) > int(clock()):
        return "retry_wait"

    # Calendar status gates only concentration (a trading-day series). Revenue
    # filings can be published on weekends and holidays, so its observer runs
    # every day even if the market calendar is unavailable.
    try:
        trading = bool(is_trading_day(local.date()))
    except Exception:
        trading = None
        state.update(calendar_status="unknown", calendar_attempts=
                     int(state.get("calendar_attempts", 0)) + 1)
        state["modules"]["chip"].update(status="failed", last_error="calendar_unknown")
    else:
        state.update(calendar_status="open" if trading else "closed", calendar_attempts=0)
        if not trading:
            state["modules"]["chip"].update(status="closed", summary=None)

    module_runners = {"chip": chip_update, "revenue": revenue_update}
    for name, runner in module_runners.items():
        module = state["modules"][name]
        if name == "chip" and trading is not True:
            continue
        if module["status"] in {"done", "failed"}:
            continue
        if int(module["attempts"]) >= MAX_ATTEMPTS:
            module["status"] = "failed"
            continue
        module["attempts"] = int(module["attempts"]) + 1
        _save_atomic(path, state)  # durable attempt-before-side-effect
        try:
            result = runner()
            if result is False or result is None:
                raise RuntimeError("module_update_failed")
            module.update(status="done", summary=result)
        except Exception:
            module.update(status="pending" if module["attempts"] < MAX_ATTEMPTS else "failed",
                          last_error="isolated_module_failure")
        _save_atomic(path, state)

    pending = [m for m in state["modules"].values() if m["status"] == "pending"]
    if pending:
        state["next_attempt_at"] = int(clock()) + RETRY_SECONDS
        _save_atomic(path, state)
        return "module_retry"

    state["report_status"] = "attempted"
    _save_atomic(path, state)  # ambiguous LINE result is never blindly resent
    chip_state = state["modules"]["chip"]
    chip_label = ("已更新" if chip_state["status"] == "done" else
                  "休市略過" if chip_state["status"] == "closed" else
                  "日曆未確認" if chip_state.get("last_error") == "calendar_unknown" else
                  "更新失敗")
    card = build_flex(day,
        chip_label,
        state["modules"]["chip"].get("summary"),
        "已更新" if state["modules"]["revenue"]["status"] == "done" else "更新失敗",
        state["modules"]["revenue"].get("summary"))
    try:
        sent = sender(card)
        if sent is False:
            raise RuntimeError("maintenance_send_failed")
    except Exception:
        state["report_status"] = "failed"
        _save_atomic(path, state)
        return "report_failed"
    state["report_status"] = "sent"
    _save_atomic(path, state)
    return "reported"


def enabled_worker_tick(now=None, *, worker_globals=None) -> str:
    """Opt-in adapter for the existing maintenance loop; always best-effort."""
    import os
    if os.environ.get("SNOWYOWL_MARKET_DATA_SYNC_ENABLED", "0").strip() != "1":
        return "disabled"
    if worker_globals is None:
        return "unconfigured"
    try:
        from research.month_revenue_artifact_v1 import pull_latest_and_merge
        from research.month_revenue_daily_v1 import sync_summary
        from research.snowyowl_chip_artifact_transport_v1 import pull_provider_artifact_and_sync
        from research.snowyowl_chip_sync_v1 import load_f10_symbols
        from research.snowyowl_chip_daily_v1 import send_flex

        env = os.environ
        token = env.get("SNOWYOWL_GITHUB_TOKEN", "").strip()
        if not token:
            return "isolated_configuration_failure"
        repo = env.get("SNOWYOWL_ARTIFACT_REPO", "ting78963/snowyowl-chip-probe-test")
        branch = env.get("SNOWYOWL_ARTIFACT_BRANCH", "main")
        chip_name = env.get("SNOWYOWL_ARTIFACT_NAME", "snowyowl-chip-daily-v1")
        revenue_name = env.get("MONTH_REVENUE_ARTIFACT_NAME", "month-revenue-daily-v1")
        db_path = "/var/data/stock-alert/shared_history_stage_v1.sqlite3"
        f10_path = "/var/data/stock-alert/f10_baseline_v1.sqlite3"
        date_value = (now or datetime.now(TPE)).astimezone(TPE).date().isoformat()

        def chip_update():
            return pull_provider_artifact_and_sync(
                db_path, f10_path, repo, chip_name, token, date_value,
                branch=branch, timeout=20)

        def revenue_update():
            merged = pull_latest_and_merge(
                db_path, f10_path, repo, revenue_name, token, date_value,
                branch=branch, timeout=30)
            symbols = load_f10_symbols(f10_path)
            summary = sync_summary(db_path, symbols, merged["target_period"])
            status = "COMPLETE" if summary["pending"] == 0 and merged.get("failed_count", 0) == 0 else "PARTIAL"
            return {**merged, **summary, "failed_count": merged.get("failed_count", 0),
                    "status": status}

        return daily_tick(
            now or datetime.now(TPE),
            state_path=Path(worker_globals["STATE_ROOT"]) / "daily_maintenance_state" / "market_data_state.json",
            is_trading_day=worker_globals["is_scheduled_open"],
            chip_update=chip_update, revenue_update=revenue_update,
            sender=lambda card: send_flex(card, environ=env),
        )
    except BaseException as exc:
        print(f"[MARKET DATA MAINT] isolated failure type={type(exc).__name__}", flush=True)
        return "isolated_failure"
