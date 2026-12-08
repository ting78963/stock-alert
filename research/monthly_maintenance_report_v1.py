"""Single, bounded after-hours maintenance coordinator for chip + revenue.

Loaded only through the existing worker maintenance loop when opt-in is enabled.
Each data module is attempted independently, then one summary FLEX is attempted.
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import time
from zoneinfo import ZoneInfo

TPE = ZoneInfo("Asia/Taipei")
MAX_ATTEMPTS = 7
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


def _count_row(target: int, valid: int) -> dict:
    missing = max(target - valid, 0)
    def cell(label, value, color="#243D56"):
        return {"type": "box", "layout": "vertical", "flex": 1,
                "alignItems": "center", "spacing": "xs", "contents": [
                    {"type": "text", "text": label, "size": "xxs", "color": "#737F8D",
                     "wrap": False, "align": "center"},
                    {"type": "text", "text": f"{value:,}" if target > 0 else "—",
                     "size": "md", "weight": "bold", "color": color,
                     "wrap": False, "align": "center"},
                ]}
    return {"type": "box", "layout": "horizontal", "spacing": "sm",
            "alignItems": "center", "contents": [
                cell("目標股票", target),
                cell("有效資料", valid),
                cell("缺值股票", missing, "#C48230"),
            ]}


def _safe_reason(value: object) -> str:
    """Only accept stable low-risk diagnostic codes, never arbitrary exception text."""
    code = str(value or "")
    allowed = {
        "artifact_missing", "artifact_download_failed", "artifact_invalid",
        "artifact_date_mismatch", "artifact_integrity_failed",
        "sqlite_sync_failed", "f10_database_missing", "github_token_missing",
        "calendar_unknown", "timeout", "network_error",
        "module_update_failed", "isolated_module_failure",
    }
    return code if code in allowed else "isolated_module_failure"


def build_flex(day: str, chip_status: str, chip_summary: dict | None,
               revenue_status: str, revenue_summary: dict | None, *,
               completed_at: str = "--:--", chip_error: str | None = None,
               revenue_error: str | None = None,
               chip_last_valid_date: str | None = None,
               revenue_last_valid_date: str | None = None,
               chip_old_data_retained: bool = False,
               revenue_old_data_retained: bool = False,
               target_count: int = 0) -> dict:
    """Create the single white/navy maintenance report after both modules terminate."""
    chip_summary = chip_summary or {}
    revenue_summary = revenue_summary or {}
    coverage = chip_summary.get("f10_coverage") or {}
    chip_total = int(coverage.get("symbols") or target_count or 0)
    chip_complete = int(coverage.get("complete") or 0)
    chip_missing = max(chip_total - chip_complete, 0)
    chip_trade_date = chip_summary.get("trade_date") or "—"

    revenue_total = int(revenue_summary.get("symbols") or target_count or 0)
    revenue_valid = int(revenue_summary.get("updated") or 0)
    revenue_missing = max(revenue_total - revenue_valid, 0)
    period_counts = revenue_summary.get("period_counts") or {}
    new_periods = int(revenue_summary.get("new_period_count") or 0)

    if chip_status == "休市・無須更新":
        chip_display, chip_color = chip_status, "#737F8D"
    elif chip_status in {"已更新", "已更新・部分缺值"}:
        chip_display, chip_color = "✓ 已更新", "#16804A"
    else:
        chip_display, chip_color = "! " + chip_status, "#C48230"
    if revenue_status in {"已更新", "已更新・部分缺值"}:
        revenue_display, revenue_color = "✓ 已更新", "#16804A"
    else:
        revenue_display, revenue_color = "! " + revenue_status, "#C48230"

    def text(value, size="sm", color="#34475B", weight="regular", *, wrap=True):
        return {"type": "text", "text": str(value), "size": size,
                "color": color, "weight": weight, "wrap": wrap}

    def status_row(label, value, color):
        return {"type": "box", "layout": "horizontal", "spacing": "sm",
                "alignItems": "center", "contents": [
                    text(label, "md", "#243D56", "bold", wrap=False),
                    text(value, "xs", color, "bold", wrap=False),
                ]}

    def pair_row(label, value, color="#34475B"):
        return {"type": "box", "layout": "horizontal", "justifyContent": "space-between",
                "alignItems": "center", "contents": [
                    text(label, "xs", "#737F8D", wrap=False),
                    text(value, "xs", color, "bold", wrap=False),
                ]}

    header = {"type": "box", "layout": "vertical", "backgroundColor": "#193B63",
              "paddingAll": "16px", "contents": [
                  text("籌碼與基本面資料維護", "lg", "#FFFFFF", "bold", wrap=False),
                  {"type": "box", "layout": "horizontal",
                   "justifyContent": "space-between", "alignItems": "center",
                   "contents": [
                       text(day, "xs", "#D5E2F0", wrap=False),
                       text(completed_at, "xs", "#FFFFFF", "bold", wrap=False),
                   ]},
              ]}

    body = [status_row("籌碼集中度", chip_display, chip_color)]
    body.append(pair_row("資料交易日", chip_trade_date))
    body.append(_count_row(chip_total, chip_complete))
    coverage_pct = (chip_complete / chip_total * 100.0) if chip_total else None
    body.append(pair_row("完整覆蓋率",
                         f"{coverage_pct:.2f}%" if coverage_pct is not None else "—",
                         "#243D56"))
    body.append({"type": "separator", "margin": "md", "color": "#D8DDE3"})

    body.append(status_row("月營收", revenue_display, revenue_color))
    body.append(text("資料來源：MOPS 官方開放資料", "xxs", "#737F8D", wrap=False))
    body.append(_count_row(revenue_total, revenue_valid))
    for period, count in sorted(period_counts.items()):
        try:
            year, month = (int(part) for part in str(period).split("-", 1))
            if year < 2013 or not 1 <= month <= 12:
                continue
        except (TypeError, ValueError):
            continue
        body.append(pair_row(f"{month}月營收", f"{int(count):,} 檔"))
    body.append(pair_row("今日新增月份", f"{new_periods:,} 檔", "#B4232C"))

    failure_rows = []
    for label, status, error, last_date, retained in (
        ("籌碼集中度", chip_status, chip_error, chip_last_valid_date, chip_old_data_retained),
        ("月營收", revenue_status, revenue_error, revenue_last_valid_date, revenue_old_data_retained),
    ):
        if error or status in {"更新失敗", "日曆未確認"}:
            failure_rows.append(text(
                f"{label}異常：{_safe_reason(error)}｜上次有效資料：{last_date or '—'}"
                f"｜保留舊資料：{'是' if retained else '否（無既有資料）'}",
                "xxs", "#C48230", wrap=True,
            ))
    if failure_rows:
        body.extend([{"type": "separator", "margin": "sm", "color": "#E3C78F"}, *failure_rows])

    terminal_ok = chip_status in {"已更新", "已更新・部分缺值", "休市・無須更新"} and revenue_status in {"已更新", "已更新・部分缺值"}
    has_partial = chip_missing > 0 or revenue_missing > 0
    if terminal_ok:
        footer = text("✓ 資料維護完成", "sm", "#16804A", "bold", wrap=False)
        note = text(
            "部分股票缺值・不影響原有辨識流程" if has_partial
            else "更新結果已保存・不影響原有辨識流程",
            "xxs", "#737F8D", wrap=True,
        )
    else:
        footer = text("! 部分更新失敗・不影響原有辨識流程",
                      "sm", "#C48230", "bold", wrap=True)
        note = text("失敗模組已隔離；舊資料狀態見上方說明",
                    "xxs", "#737F8D", wrap=True)
    body.extend([{"type": "separator", "margin": "sm", "color": "#D8DDE3"},
                 footer, note])
    return {"type": "flex", "altText": f"{day} 籌碼與基本面資料維護",
            "contents": {"type": "bubble", "size": "mega", "header": header,
                         "body": {"type": "box", "layout": "vertical", "spacing": "sm",
                                  "paddingAll": "16px", "backgroundColor": "#FFFFFF",
                                  "contents": body}}}


def _reason_code(exc: Exception) -> str:
    name = type(exc).__name__
    if name in {"TimeoutError", "Timeout"}:
        return "timeout"
    if name in {"URLError", "ConnectionError", "HTTPError"}:
        return "network_error"
    if name == "ArtifactTransportError":
        return "artifact_invalid"
    if name == "ChipSyncError":
        return "artifact_integrity_failed"
    if name == "LatestDataError":
        return "artifact_integrity_failed"
    if isinstance(exc, RuntimeError) and str(exc) == "github_token_missing":
        return "github_token_missing"
    if isinstance(exc, RuntimeError) and str(exc) == "module_update_failed":
        return "module_update_failed"
    return "isolated_module_failure"


def daily_tick(now: datetime, *, state_path, is_trading_day,
               chip_update, revenue_update, sender, clock=time.time,
               last_valid_reader=None, target_count: int = 0) -> str:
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
        if last_valid_reader is not None:
            try:
                last_date = last_valid_reader("chip")
                state["modules"]["chip"]["last_valid_date"] = last_date
                state["modules"]["chip"]["old_data_retained"] = bool(last_date)
            except Exception:
                state["modules"]["chip"]["old_data_retained"] = False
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
            # A successful retry supersedes the previous failure diagnosis.
            module.pop("last_error", None)
            module["old_data_retained"] = False
        except Exception as exc:
            module.update(status="pending" if module["attempts"] < MAX_ATTEMPTS else "failed",
                          last_error=_safe_reason(_reason_code(exc)))
            if last_valid_reader is not None:
                try:
                    last_date = last_valid_reader(name)
                    module["last_valid_date"] = last_date
                    module["old_data_retained"] = bool(last_date)
                except Exception:
                    module["last_valid_date"] = None
                    module["old_data_retained"] = False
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
                  "休市・無須更新" if chip_state["status"] == "closed" else
                  "日曆未確認" if chip_state.get("last_error") == "calendar_unknown" else
                  "更新失敗")
    revenue_state = state["modules"]["revenue"]
    revenue_label = "已更新" if revenue_state["status"] == "done" else "更新失敗"
    chip_state = state["modules"]["chip"]
    card = build_flex(
        day, chip_label, chip_state.get("summary"),
        revenue_label, revenue_state.get("summary"),
        completed_at=local.strftime("%H:%M"),
        chip_error=chip_state.get("last_error"),
        revenue_error=revenue_state.get("last_error"),
        chip_last_valid_date=chip_state.get("last_valid_date"),
        revenue_last_valid_date=revenue_state.get("last_valid_date"),
        chip_old_data_retained=bool(chip_state.get("old_data_retained")),
        revenue_old_data_retained=bool(revenue_state.get("old_data_retained")),
        target_count=target_count,
    )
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


def _last_valid_date(db_path: str, module: str) -> str | None:
    import sqlite3
    path = Path(db_path)
    if not path.is_file():
        return None
    table, column, condition = (
        ("chip_concentration_latest", "trade_date", "")
        if module == "chip" else
        ("stock_month_revenue_latest", "data_updated_date", " WHERE revenue_period IS NOT NULL")
    )
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=0.35) as conn:
            return conn.execute(
                f"SELECT MAX({column}) FROM {table}{condition}"
            ).fetchone()[0]
    except sqlite3.Error:
        return None


def enabled_worker_tick(now=None, *, worker_globals=None) -> str:
    """Opt-in adapter for the existing maintenance loop; always best-effort."""
    import os
    if os.environ.get("SNOWYOWL_MARKET_DATA_SYNC_ENABLED", "0").strip() != "1":
        return "disabled"
    if worker_globals is None:
        return "unconfigured"
    try:
        from research.latest_market_data_v1 import pull_latest_revenue_artifact_and_sync
        from research.snowyowl_chip_artifact_transport_v1 import pull_latest_chip_artifact_and_sync
        from research.snowyowl_chip_daily_v1 import send_flex

        env = os.environ
        token = env.get("SNOWYOWL_GITHUB_TOKEN", "").strip()
        repo = env.get("SNOWYOWL_ARTIFACT_REPO", "ting78963/snowyowl-chip-probe-test")
        branch = env.get("SNOWYOWL_ARTIFACT_BRANCH", "main")
        chip_name = env.get("SNOWYOWL_ARTIFACT_NAME", "chip-concentration-latest-v1")
        revenue_name = env.get("MONTH_REVENUE_ARTIFACT_NAME", "month-revenue-latest-v1")
        db_path = "/var/data/stock-alert/shared_history_stage_v1.sqlite3"
        f10_path = "/var/data/stock-alert/f10_baseline_v1.sqlite3"
        try:
            from research.snowyowl_chip_sync_v1 import load_f10_symbols
            target_count = len(load_f10_symbols(f10_path))
        except Exception:
            target_count = 0
        date_value = (now or datetime.now(TPE)).astimezone(TPE).date().isoformat()

        def require_github_token():
            if not token:
                # Let the existing bounded maintenance state machine record and
                # report the isolated failure; never reach an HTTP adapter.
                raise RuntimeError("github_token_missing")

        def chip_update():
            require_github_token()
            return pull_latest_chip_artifact_and_sync(
                db_path, f10_path, repo, chip_name, token, date_value,
                branch=branch, timeout=20)

        def revenue_update():
            require_github_token()
            # Render receives one calculated row per current F10 symbol only.
            # It does not restore, retain, or calculate from the private history DB.
            return pull_latest_revenue_artifact_and_sync(
                db_path, f10_path, repo, revenue_name, token, date_value,
                branch=branch, timeout=30)

        return daily_tick(
            now or datetime.now(TPE),
            state_path=Path(worker_globals["STATE_ROOT"]) / "daily_maintenance_state" / "market_data_state.json",
            is_trading_day=worker_globals["is_scheduled_open"],
            chip_update=chip_update, revenue_update=revenue_update,
            sender=lambda card: send_flex(card, environ=env),
            last_valid_reader=lambda module: _last_valid_date(db_path, module),
            target_count=target_count,
        )
    except BaseException as exc:
        print(f"[MARKET DATA MAINT] isolated failure type={type(exc).__name__}", flush=True)
        return "isolated_failure"
