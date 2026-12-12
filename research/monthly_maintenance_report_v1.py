"""Single, bounded after-hours maintenance coordinator for chip + revenue.

Loaded only through the existing worker maintenance loop when opt-in is enabled.
Each data module is attempted independently, then one summary FLEX is attempted.
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

TPE = ZoneInfo("Asia/Taipei")
MAX_ATTEMPTS = 7
RETRY_SECONDS = 300
MAX_WORKFLOW_DISPATCHES = 3
MAX_JOB_RERUNS = 3
UPSTREAM_RETRY_WINDOW_SECONDS = 3600
UPSTREAM_COOLDOWN_SECONDS = 300
EXHAUSTED_COOLDOWN_SECONDS = 1800
GITHUB_TIMEOUT_SECONDS = 10
WORKFLOW_FILE = "market-data-latest-once.yml"


def _save_atomic(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(path.suffix + ".pending")
    pending.write_text(json.dumps(obj, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    pending.replace(path)


def _initial(day: str) -> dict:
    return {"day": day, "modules": {
        "chip": {"status": "pending", "attempts": 0},
        "revenue": {"status": "pending", "attempts": 0}},
        "report_status": "pending", "failure_report_status": "pending",
        "completion_report_status": "pending", "upstream_dispatches": 0,
        "upstream_reruns": {"chip": 0, "revenue": 0},
        "upstream_budget_started_at": 0,
        "upstream_last_action_at": 0, "upstream_last_action": None,
        "upstream_failures": 0, "upstream_last_counted_failure_id": None,
        "calendar_attempts": 0,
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
    # Migrate same-day state written by the prior bounded-only coordinator.
    state.setdefault("failure_report_status", "pending")
    state.setdefault("completion_report_status", "pending")
    state.setdefault("upstream_dispatches", 0)
    state.setdefault("upstream_reruns", {"chip": 0, "revenue": 0})
    state.setdefault("upstream_budget_started_at", 0)
    state.setdefault("upstream_last_action_at", 0)
    state.setdefault("upstream_last_action", None)
    state.setdefault("upstream_failures", 0)
    state.setdefault("upstream_last_counted_failure_id", None)
    for module in modules.values():
        if module.get("status") == "failed":
            module["status"] = "pending"
            module["attempts"] = 0
            module["failure_rounds"] = max(1, int(module.get("failure_rounds", 0)))
    if state.get("report_status") == "sent":
        statuses = [m.get("status") for m in modules.values()]
        if all(s in {"done", "closed"} for s in statuses):
            state["completion_report_status"] = "sent"
        else:
            state["failure_report_status"] = "sent"
    elif state.get("report_status") in {"attempted", "failed"}:
        statuses = [m.get("status") for m in modules.values()]
        if any(s == "pending" for s in statuses):
            state["failure_report_status"] = state["report_status"]
        elif all(s in {"done", "closed"} for s in statuses):
            state["completion_report_status"] = state["report_status"]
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
        "sqlite_sync_failed", "f10_database_missing", "current_data_unverified",
        "upstream_workflow_failed",
        "github_token_missing",
        "calendar_unknown", "timeout", "network_error",
        "module_update_failed", "isolated_module_failure",
        "github_actions_write_required", "github_actions_read_required", "github_token_invalid",
        "github_workflow_not_found", "github_dispatch_rejected",
        "github_api_network_error", "github_api_http_error",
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
    closed = chip_status == "休市・無須更新"
    chip_unknown = closed and (not coverage or not chip_summary.get("trade_date"))
    chip_total = 0 if chip_unknown else int(coverage.get("symbols") or target_count or 0)
    chip_complete = int(coverage.get("complete") or 0)
    chip_missing = max(chip_total - chip_complete, 0)
    chip_trade_date = chip_summary.get("trade_date") or ("未能確認" if chip_unknown else "—")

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
        if revenue_summary.get("changed_count") == 0:
            revenue_display, revenue_color = "已核對・無變動", "#737F8D"
        else:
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
    changed_count = revenue_summary.get("changed_count")
    if type(changed_count) is int and changed_count > 0:
        body.append(pair_row("新增或修正", f"{changed_count:,} 檔"))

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
    return {"type": "flex", "altText": f"{day} 籌碼與基本面資料維護｜{'完成' if terminal_ok else '失敗'}",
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
    detail = str(exc).split(":", 1)[0]
    if name == "ArtifactTransportError":
        if detail in {"no_usable_artifact_found", "artifact_list_missing",
                      "github_artifact_http_404", "github_artifact_http_410"}:
            return "artifact_missing"
        if detail in {
            "artifact_archive_invalid", "artifact_payload_invalid",
            "artifact_payload_schema_invalid", "artifact_data_class_mismatch",
            "artifact_size_limit_exceeded", "artifact_member_set_invalid",
            "artifact_path_invalid", "artifact_compression_invalid",
            "artifact_compression_ratio_exceeded",
        }:
            return "artifact_integrity_failed"
        return detail if detail in {
            "insecure_artifact_redirect", "artifact_redirect_rejected",
            "github_artifact_http_429", "github_artifact_http_error",
        } else "artifact_download_failed"
    if name == "RevenueArtifactError":
        return detail if detail.startswith("artifact_") else "artifact_download_failed"
    if name == "ChipSyncError":
        if detail in {"target_database_missing", "target_database_unavailable",
                      "target_table_schema_mismatch", "sqlite_transaction_failed"}:
            return "sqlite_sync_failed"
        if detail.startswith("source_date_") or detail.startswith("matrix_date_"):
            return "artifact_date_mismatch"
        if detail.startswith("f10_"):
            return "f10_database_missing" if detail == "f10_database_missing" else "isolated_module_failure"
        return "artifact_integrity_failed"
    if name == "LatestDataError":
        if detail in {"target_database_missing", "revenue_latest_sqlite_sync_failed"}:
            return "sqlite_sync_failed"
        if detail.startswith("revenue_row_date_") or detail in {
            "invalid_data_date", "noncanonical_data_date", "refuse_stale_revenue_package",
        }:
            return "artifact_date_mismatch"
        if detail == "revenue_artifact_or_sync_failed":
            return "artifact_download_failed"
        return "artifact_integrity_failed"
    if isinstance(exc, RuntimeError) and str(exc) == "github_token_missing":
        return "github_token_missing"
    if isinstance(exc, RuntimeError) and str(exc) == "module_update_failed":
        return "module_update_failed"
    if isinstance(exc, RuntimeError):
        safe_codes = {
            "github_actions_write_required", "github_actions_read_required",
            "github_token_invalid", "github_workflow_not_found",
            "github_dispatch_rejected", "github_api_network_error",
            "github_api_http_error",
        }
        if str(exc) in safe_codes:
            return str(exc)
    return "isolated_module_failure"


def _requires_upstream_refresh(exc: Exception) -> bool:
    """Return true only when the producer output itself is absent/rejected.

    Network/download and local SQLite failures retry the same published package;
    malformed, stale, or incomplete output requires a fresh producer run.
    """
    name = type(exc).__name__
    detail = str(exc).split(":", 1)[0]
    if name == "ArtifactTransportError":
        return detail in {
            "no_usable_artifact_found", "artifact_list_missing",
            "github_artifact_http_404", "github_artifact_http_410",
            "artifact_archive_invalid", "artifact_payload_invalid",
            "artifact_payload_schema_invalid", "artifact_data_class_mismatch",
            "artifact_size_limit_exceeded",
            "artifact_member_set_invalid", "artifact_path_invalid",
            "artifact_compression_invalid", "artifact_compression_ratio_exceeded",
        }
    if name == "RevenueArtifactError":
        return detail in {
            "artifact_member_set_invalid", "artifact_member_invalid",
            "artifact_compression_ratio_exceeded", "artifact_manifest_too_large",
            "artifact_manifest_invalid", "artifact_archive_invalid",
            "artifact_database_too_large", "artifact_database_hash_mismatch",
            "artifact_schema_invalid", "artifact_data_class_invalid",
            "artifact_source_invalid", "artifact_identity_invalid",
        }
    if name == "ChipSyncError":
        return detail not in {
            "target_database_missing", "target_database_unavailable",
            "target_table_schema_mismatch", "sqlite_transaction_failed",
            "f10_database_missing", "f10_member_read_failed",
            "f10_member_universe_invalid",
        }
    if name == "LatestDataError":
        return detail not in {
            "target_database_missing", "revenue_latest_sqlite_sync_failed",
            "revenue_artifact_or_sync_failed",
        }
    return False


def _github_request(method: str, url: str, token: str, *, body: dict | None = None,
                    timeout: int = GITHUB_TIMEOUT_SECONDS, opener=urlopen):
    """Small GitHub REST client. Errors are reduced to safe codes by callers."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "stock-alert-market-maintenance",
    })
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read()
            if response.status in {204, 202} or not raw:
                return {}
            return json.loads(raw.decode("utf-8"))
    except HTTPError as exc:
        status = getattr(exc, "code", None)
        reason = ({401: "github_token_invalid",
                   403: "github_actions_write_required" if method == "POST"
                   else "github_actions_read_required",
                   404: "github_workflow_not_found", 422: "github_dispatch_rejected"}
                  .get(status, "github_api_http_error"))
        raise RuntimeError(reason) from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("github_api_network_error") from None


def _run_is_taipei_day(run: dict, day: str) -> bool:
    try:
        created = datetime.fromisoformat(str(run["created_at"]).replace("Z", "+00:00"))
        return created.astimezone(TPE).date().isoformat() == day
    except (KeyError, TypeError, ValueError):
        return False


def coordinate_upstream(state: dict, day: str, token: str, repo: str, branch: str = "main",
                        *, now: datetime | None = None, request_json=None,
                        persist=None, eligible_modules: set[str] | None = None) -> dict:
    """Check today's producer run; dispatch missing jobs; retry inside an hourly budget.

    A successful producer is not sufficient: caller still requires the existing
    artifact validation and SQLite sync before a module becomes done.
    """
    if not token:
        raise RuntimeError("github_token_missing")
    request_json = request_json or (lambda method, url, body=None:
        _github_request(method, url, token, body=body))
    owner, name = repo.split("/", 1)
    base = f"https://api.github.com/repos/{owner}/{name}"
    workflow = base + f"/actions/workflows/{WORKFLOW_FILE}"
    local_now = (now or datetime.now(TPE)).astimezone(TPE)
    latest_day = state.get("day") or day
    runs_data = request_json("GET", workflow + "/runs?per_page=100")
    runs = [r for r in runs_data.get("workflow_runs", [])
            if _run_is_taipei_day(r, latest_day)
            and r.get("head_branch") == branch
            and r.get("event") in {"schedule", "workflow_dispatch"}]
    runs.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    now_epoch = int(local_now.timestamp())
    budget_started = int(state.get("upstream_budget_started_at") or 0)
    if budget_started <= 0:
        # Migrate older same-day states without restoring an exhausted lifetime cap.
        budget_started = int(state.get("upstream_last_action_at") or now_epoch)
        state["upstream_budget_started_at"] = budget_started
    if now_epoch < budget_started or now_epoch - budget_started >= UPSTREAM_RETRY_WINDOW_SECONDS:
        budget_started = now_epoch
        state["upstream_budget_started_at"] = budget_started
        state["upstream_dispatches"] = 0
        state["upstream_reruns"] = {"chip": 0, "revenue": 0}
    budget_retry_after = max(UPSTREAM_COOLDOWN_SECONDS,
                             budget_started + UPSTREAM_RETRY_WINDOW_SECONDS - now_epoch)
    pending_modules = {n for n, m in state["modules"].items()
                       if m.get("status") == "pending"
                       and (eligible_modules is None or n in eligible_modules)}
    if not pending_modules:
        return {"ready": set(), "waiting": False, "reason": "no_pending_modules"}

    def dispatch_selected(modules: set[str]):
        if not modules:
            return {"ready": set(), "waiting": False, "reason": "no_pending_modules"}
        last_action = int(state.get("upstream_last_action_at") or 0)
        if last_action and now_epoch - last_action < UPSTREAM_COOLDOWN_SECONDS:
            return {"ready": set(), "waiting": True, "reason": "dispatch_cooldown",
                    "retry_after_seconds": UPSTREAM_COOLDOWN_SECONDS - (now_epoch - last_action)}
        if int(state.get("upstream_dispatches", 0)) >= MAX_WORKFLOW_DISPATCHES:
            return {"ready": set(), "waiting": True, "reason": "retry_budget_cooldown",
                    "retry_after_seconds": budget_retry_after}
        # Persist before side effect. If HTTP response is lost, next tick queries
        # runs first and respects the cooldown instead of blindly dispatching.
        state["upstream_dispatches"] = int(state.get("upstream_dispatches", 0)) + 1
        state["upstream_last_action_at"] = now_epoch
        state["upstream_last_action"] = "dispatch"
        for name in modules:
            module = state["modules"][name]
            if module.get("needs_upstream_refresh"):
                module.setdefault("refresh_after_run_id", int(runs[0]["id"]) if runs else 0)
        if persist:
            persist(state)
        request_json("POST", workflow + "/dispatches", {
            "ref": branch,
            "inputs": {
                "run_chip": "true" if "chip" in modules else "false",
                "run_revenue": "true" if "revenue" in modules else "false",
            },
        })
        return {"ready": set(), "waiting": True, "reason": "workflow_dispatched"}

    if not runs:
        return dispatch_selected(pending_modules)

    run = runs[0]
    status = run.get("status")
    if status != "completed":
        return {"ready": set(), "waiting": True, "reason": "workflow_running"}
    jobs_data = request_json("GET", base + f"/actions/runs/{run['id']}/jobs?per_page=100")
    jobs = jobs_data.get("jobs", [])
    ready = {j.get("name") for j in jobs
             if j.get("conclusion") == "success" and j.get("name") in pending_modules}
    failed = [j for j in jobs if j.get("name") in pending_modules
              and j.get("conclusion") in {"failure", "cancelled", "timed_out"}]
    skipped = {j.get("name") for j in jobs
               if j.get("name") in pending_modules and j.get("conclusion") == "skipped"}
    if run.get("conclusion") == "success":
        current_run_id = int(run["id"])
        refresh_waiting = set()
        for name in pending_modules & ready:
            module = state["modules"][name]
            if module.get("needs_upstream_refresh"):
                baseline = module.get("refresh_after_run_id")
                if baseline is None:
                    baseline = current_run_id
                    module["refresh_after_run_id"] = current_run_id
                if current_run_id <= int(baseline):
                    ready.discard(name)
                    refresh_waiting.add(name)
                    continue
                module.pop("needs_upstream_refresh", None)
                module.pop("refresh_after_run_id", None)
            module["producer_run_id"] = current_run_id
        if persist and (ready or refresh_waiting):
            persist(state)
        skipped |= pending_modules - ready
        if not skipped:
            return {"ready": ready, "waiting": False, "reason": "workflow_success"}
        result = dispatch_selected(skipped)
        result["ready"] = ready
        return result
    last_action = int(state.get("upstream_last_action_at") or 0)
    failure_id = f"{run.get('id')}:{run.get('run_attempt', 1)}"
    if failed and (not last_action or now_epoch - last_action >= UPSTREAM_COOLDOWN_SECONDS):
        job = failed[0]
        module_name = job["name"]
        reruns = state.setdefault("upstream_reruns", {"chip": 0, "revenue": 0})
        if int(reruns.get(module_name, 0)) < MAX_JOB_RERUNS:
            reruns[module_name] = int(reruns.get(module_name, 0)) + 1
            state["upstream_last_action_at"] = now_epoch
            state["upstream_last_action"] = "rerun:" + module_name
            if persist:
                persist(state)
            request_json("POST", base + f"/actions/jobs/{job['id']}/rerun", {})
            return {"ready": ready, "waiting": True, "reason": "failed_job_rerun",
                    "failure_id": failure_id}
        # A job that exhausted its rerun allowance gets a fresh workflow run
        # after the same bounded hourly budget permits it.
        result = dispatch_selected(pending_modules - ready)
        result["failure_id"] = failure_id
        return result
    if failed and last_action and now_epoch - last_action < UPSTREAM_COOLDOWN_SECONDS:
        return {"ready": ready, "waiting": True, "reason": "failed_job_cooldown",
                "retry_after_seconds": UPSTREAM_COOLDOWN_SECONDS - (now_epoch - last_action),
                "failure_id": failure_id}
    if skipped:
        result = dispatch_selected(skipped)
        result["ready"] = ready
        result["failure_id"] = failure_id
        return result
    # Workflow-level cancellation/failure without a rerunnable job is recovered
    # with a new run, but only for modules that remain pending.
    if not (pending_modules - ready):
        return {"ready": ready, "waiting": False, "reason": "workflow_jobs_ready"}
    result = dispatch_selected(pending_modules - ready)
    result["failure_id"] = failure_id
    return result


def daily_tick(now: datetime, *, state_path, is_trading_day,
               chip_update, revenue_update, sender, clock=time.time,
               last_valid_reader=None, target_count: int = 0,
               upstream_gate=None, current_data_reader=None, prior_chip_reader=None) -> str:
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
        state["modules"]["chip"].update(status="pending", last_error="calendar_unknown")
        if last_valid_reader is not None:
            try:
                last_date = last_valid_reader("chip")
                state["modules"]["chip"]["last_valid_date"] = last_date
                state["modules"]["chip"]["old_data_retained"] = bool(last_date)
            except Exception:
                state["modules"]["chip"]["old_data_retained"] = False
        state["next_attempt_at"] = int(clock()) + RETRY_SECONDS
    else:
        state.update(calendar_status="open" if trading else "closed", calendar_attempts=0)
        if trading:
            state["modules"]["chip"].pop("last_error", None)
        if not trading:
            chip = state["modules"]["chip"]
            if chip.get("status") != "closed":
                chip.update(status="closed", summary=None)
            chip.pop("last_error", None)
            if (chip.get("summary") is None and prior_chip_reader is not None
                    and state.get("completion_report_status") == "pending"):
                try:
                    chip["summary"] = prior_chip_reader(day)
                except Exception:
                    pass  # Unknown coverage must not turn into a fake 0%.

    # Reconcile persisted state against the actual latest-only SQLite tables.
    # This closes the restart/state-loss gap: a complete, current F10 snapshot
    # is authoritative evidence that the module already finished today.
    if current_data_reader is not None:
        eligible_for_reconcile = {"revenue"} | ({"chip"} if trading is True else set())
        for name in eligible_for_reconcile:
            module = state["modules"][name]
            if module["status"] not in {"pending", "done"}:
                continue
            try:
                summary = current_data_reader(name, day)
            except Exception:
                summary = None
            if isinstance(summary, dict):
                old_summary = module.get("summary") or {}
                if name == "revenue" and old_summary.get("data_updated_date") == day:
                    count = old_summary.get("changed_count")
                    if type(count) is int and count >= 0:
                        summary = {**summary, "changed_count": count,
                                   "new_period_count": old_summary.get("new_period_count", 0)}
                module.update(status="done", summary=summary, old_data_retained=False)
                module.pop("last_error", None)
            elif module["status"] == "done":
                # The state file alone is not proof that today's rows still
                # exist. Reopen only this module for sync/retrieval.
                module.update(status="pending", summary=None,
                              last_error="current_data_unverified")

    pending_names = {name for name, module in state["modules"].items()
                     if module["status"] == "pending"}
    ready_names = set(pending_names)
    if pending_names and upstream_gate is not None:
        try:
            eligible = {"revenue"} if trading is None else {"chip", "revenue"}
            gate = upstream_gate(
                state, local, lambda _state=None: _save_atomic(path, state), eligible)
            ready_names = set(gate.get("ready", set()))
            failure_id = gate.get("failure_id")
            if failure_id and failure_id != state.get("upstream_last_counted_failure_id"):
                state["upstream_failures"] = int(state.get("upstream_failures", 0)) + 1
                state["upstream_last_counted_failure_id"] = failure_id
                state["upstream_last_error"] = "upstream_workflow_failed"
                for name in eligible:
                    if state["modules"][name].get("status") == "pending":
                        state["modules"][name]["last_error"] = "upstream_workflow_failed"
            if not gate.get("waiting"):
                state["upstream_failures"] = 0
                state.pop("upstream_last_error", None)
            if gate.get("waiting") and not ready_names:
                if gate.get("reason") not in {"workflow_running", "workflow_dispatched",
                                               "dispatch_cooldown", "failed_job_rerun",
                                               "failed_job_cooldown", "retry_budget_cooldown",
                                               } and not failure_id:
                    state["upstream_failures"] = int(state.get("upstream_failures", 0)) + 1
                    state["upstream_last_error"] = gate.get("reason", "module_update_failed")
                    safe_error = _safe_reason(state["upstream_last_error"])
                    for name in eligible:
                        module = state["modules"][name]
                        if module.get("status") == "pending":
                            module["last_error"] = safe_error
                retry_after = int(gate.get("retry_after_seconds") or UPSTREAM_COOLDOWN_SECONDS)
                state["next_attempt_at"] = int(clock()) + max(UPSTREAM_COOLDOWN_SECONDS, retry_after)
                _save_atomic(path, state)
                if (int(state.get("upstream_failures", 0)) >= MAX_ATTEMPTS
                        or int(state.get("calendar_attempts", 0)) >= MAX_ATTEMPTS):
                    state["upstream_failures"] = 0
                    state["calendar_attempts"] = 0
                    state["next_attempt_at"] = int(clock()) + EXHAUSTED_COOLDOWN_SECONDS
                    _save_atomic(path, state)
                    return _send_status_report(
                        state, path, day, local, sender, target_count,
                        kind="failure",
                        chip_status=_module_report_status(state["modules"]["chip"], trading, "chip"),
                        revenue_status=_module_report_status(state["modules"]["revenue"], trading, "revenue"))
                return "upstream_wait"
        except Exception as exc:
            state["upstream_failures"] = int(state.get("upstream_failures", 0)) + 1
            state["upstream_last_error"] = _safe_reason(_reason_code(exc))
            for name in eligible:
                module = state["modules"][name]
                if module.get("status") == "pending":
                    module["last_error"] = state["upstream_last_error"]
            state["next_attempt_at"] = int(clock()) + UPSTREAM_COOLDOWN_SECONDS
            _save_atomic(path, state)
            if (int(state["upstream_failures"]) >= MAX_ATTEMPTS
                    or int(state.get("calendar_attempts", 0)) >= MAX_ATTEMPTS):
                state["upstream_failures"] = 0
                state["calendar_attempts"] = 0
                state["next_attempt_at"] = int(clock()) + EXHAUSTED_COOLDOWN_SECONDS
                _save_atomic(path, state)
                return _send_status_report(
                    state, path, day, local, sender, target_count,
                    kind="failure",
                    chip_status=_module_report_status(state["modules"]["chip"], trading, "chip"),
                    revenue_status=_module_report_status(state["modules"]["revenue"], trading, "revenue"))
            return "upstream_error_retry"

    module_runners = {"chip": chip_update, "revenue": revenue_update}
    for name, runner in module_runners.items():
        module = state["modules"][name]
        if name == "chip" and trading is not True:
            continue
        if module["status"] != "pending" or name not in ready_names:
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
            module.update(status="pending", last_error=_safe_reason(_reason_code(exc)))
            if _requires_upstream_refresh(exc):
                module["needs_upstream_refresh"] = True
                if module.get("producer_run_id") is not None:
                    module["refresh_after_run_id"] = int(module["producer_run_id"])
            else:
                module.pop("needs_upstream_refresh", None)
                module.pop("refresh_after_run_id", None)
            if last_valid_reader is not None:
                try:
                    last_date = last_valid_reader(name)
                    module["last_valid_date"] = last_date
                    module["old_data_retained"] = bool(last_date)
                except Exception:
                    module["last_valid_date"] = None
                    module["old_data_retained"] = False
            if module["attempts"] >= MAX_ATTEMPTS:
                module["attempts"] = 0
                module["failure_rounds"] = int(module.get("failure_rounds", 0)) + 1
                module["last_failure_at"] = int(clock())
        _save_atomic(path, state)

    pending = [m for m in state["modules"].values() if m["status"] == "pending"]
    if pending:
        exhausted = any(int(m.get("failure_rounds", 0)) > 0
                        and int(m.get("attempts", 0)) == 0
                        and int(clock()) - int(m.get("last_failure_at", 0)) < 60
                        for m in pending)
        state["next_attempt_at"] = int(clock()) + (
            EXHAUSTED_COOLDOWN_SECONDS if exhausted else RETRY_SECONDS)
        _save_atomic(path, state)
        failure_due = (any(int(m.get("failure_rounds", 0)) > 0 for m in pending)
                       or int(state.get("calendar_attempts", 0)) >= MAX_ATTEMPTS
                       or int(state.get("upstream_failures", 0)) >= MAX_ATTEMPTS)
        if failure_due and state.get("failure_report_status") == "pending":
            return _send_status_report(
                state, path, day, local, sender, target_count,
                kind="failure",
                chip_status=_module_report_status(state["modules"]["chip"], trading, "chip"),
                revenue_status=_module_report_status(state["modules"]["revenue"], trading, "revenue"))
        return "module_retry"

    state["upstream_failures"] = 0
    state.pop("upstream_last_error", None)
    state["next_attempt_at"] = 0
    revenue = state["modules"]["revenue"].get("summary") or {}
    change_count = revenue.get("changed_count")
    if (trading is False and state.get("completion_report_status") == "pending"
            and revenue.get("data_updated_date") == day
            and type(change_count) is int and change_count == 0):
        state["completion_report_status"] = "skipped"
        state["report_status"] = "skipped"
        _save_atomic(path, state)
        return "closed_no_change"
    _save_atomic(path, state)
    return _send_status_report(
        state, path, day, local, sender, target_count,
        kind="completion",
        chip_status=_module_report_status(state["modules"]["chip"], trading, "chip"),
        revenue_status=_module_report_status(state["modules"]["revenue"], trading, "revenue"))


def _module_report_status(module: dict, trading, name: str) -> str:
    if name == "chip" and trading is False:
        return "休市・無須更新"
    if name == "chip" and trading is None:
        return "日曆未確認"
    if module.get("status") == "done":
        return "已更新"
    if module.get("status") == "closed":
        return "休市・無須更新"
    return "更新失敗" if module.get("last_error") else "更新中"


def _send_status_report(state: dict, path: Path, day: str, local: datetime,
                        sender, target_count: int, *, kind: str,
                        chip_status: str, revenue_status: str) -> str:
    key = "failure_report_status" if kind == "failure" else "completion_report_status"
    if state.get(key) != "pending":
        return "report_already_attempted"
    state[key] = "attempted"
    state["report_status"] = "attempted"
    _save_atomic(path, state)  # ambiguous LINE response is never blindly resent
    chip_state, revenue_state = state["modules"]["chip"], state["modules"]["revenue"]
    card = build_flex(
        day, chip_status, chip_state.get("summary"),
        revenue_status, revenue_state.get("summary"),
        completed_at=local.strftime("%H:%M"),
        chip_error=chip_state.get("last_error") or (
            state.get("upstream_last_error") if chip_state.get("status") == "pending" else None),
        revenue_error=revenue_state.get("last_error") or (
            state.get("upstream_last_error") if revenue_state.get("status") == "pending" else None),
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
        state[key] = "failed"
        state["report_status"] = "failed"
        _save_atomic(path, state)
        return "failure_report_failed" if kind == "failure" else "completion_report_failed"
    state[key] = "sent"
    state["report_status"] = "sent"
    _save_atomic(path, state)
    return "failure_reported" if kind == "failure" else "reported"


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


def _prior_chip_summary(db_path: str, f10_db_path: str, day: str) -> dict | None:
    """A closed day only displays the latest stored trading snapshot before it."""
    import math
    import sqlite3
    from contextlib import closing
    from research.snowyowl_chip_sync_v1 import load_f10_symbols

    symbols = set(load_f10_symbols(f10_db_path))
    if not symbols:
        return None
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.35)) as conn:
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            "SELECT stock_id,trade_date,concentration_1d,concentration_3d,concentration_5d "
            "FROM chip_concentration_latest WHERE trade_date=("
            "SELECT MAX(trade_date) FROM chip_concentration_latest WHERE trade_date < ?)",
            (day,)).fetchall()
    relevant = [r for r in rows if str(r[0]) in symbols]
    if not relevant:
        return None
    date = relevant[0][1]
    if datetime.fromisoformat(date).date().isoformat() != date:
        return None
    complete = sum(all(v is not None and math.isfinite(float(v)) for v in r[2:5])
                   for r in relevant)
    return {"trade_date": date,
            "f10_coverage": {"symbols": len(symbols), "complete": complete}}


def _current_sync_summary(db_path: str, f10_db_path: str, module: str,
                          expected_date: str) -> dict | None:
    """Read-only duplicate-prevention check for data already atomically synced today.

    A date on one row is insufficient: the stored symbol set must exactly match
    the current F10 roster and every row must carry today's update date.
    """
    import math
    import sqlite3
    from contextlib import closing
    from research.snowyowl_chip_sync_v1 import load_f10_symbols

    try:
        symbols = set(load_f10_symbols(f10_db_path))
        path = Path(db_path)
        if not symbols or not path.is_file():
            return None
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.35)) as conn:
            if module == "chip":
                rows = conn.execute(
                    "SELECT stock_id,trade_date,concentration_1d,"
                    "concentration_3d,concentration_5d FROM chip_concentration_latest"
                ).fetchall()
                if not rows or {str(r[0]) for r in rows} != symbols:
                    return None
                if any(r[1] != expected_date for r in rows):
                    return None
                complete = 0
                for row in rows:
                    values = row[2:5]
                    if any(v is not None and not math.isfinite(float(v)) for v in values):
                        return None
                    complete += int(all(v is not None for v in values))
                return {
                    "trade_date": expected_date,
                    "f10_coverage": {"symbols": len(rows), "complete": complete},
                }

            if module == "revenue":
                rows = conn.execute(
                    "SELECT stock_id,revenue_period,revenue,yoy_pct,mom_pct,"
                    "first_observed_date,data_updated_date FROM stock_month_revenue_latest"
                ).fetchall()
                if not rows or {str(r[0]) for r in rows} != symbols:
                    return None
                if any(r[6] != expected_date for r in rows):
                    return None
                periods: dict[str, int] = {}
                updated = 0
                new_period_count = 0
                for row in rows:
                    _, period, revenue, yoy, mom, first_seen, _ = row
                    for value in (revenue, yoy, mom):
                        if value is not None and not math.isfinite(float(value)):
                            return None
                    if period is not None:
                        period = str(period)
                        if len(period) != 7 or period[4] != "-":
                            return None
                        periods[period] = periods.get(period, 0) + 1
                        updated += 1
                        new_period_count += int(first_seen == expected_date)
                return {
                    "data_updated_date": expected_date,
                    "symbols": len(rows),
                    "updated": updated,
                    "period_counts": dict(sorted(periods.items())),
                    "new_period_count": new_period_count,
                }
    except Exception:
        # This is a best-effort read-only guard. Missing F10/table, locked or
        # corrupt SQLite must fall through to the normal isolated sync path.
        return None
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

        def upstream_gate(state, local_now, persist, eligible):
            if not token:
                # Existing artifact adapters will record the isolated missing
                # credential without making a GitHub request.
                return {"ready": {"chip", "revenue"}, "waiting": False,
                        "reason": "artifact_only_no_dispatch_token"}
            return coordinate_upstream(
                state, local_now.date().isoformat(), token, repo, "main",
                now=local_now, persist=persist, eligible_modules=eligible,
            )

        return daily_tick(
            now or datetime.now(TPE),
            state_path=Path(worker_globals["STATE_ROOT"]) / "daily_maintenance_state" / "market_data_state.json",
            is_trading_day=worker_globals["is_scheduled_open"],
            chip_update=chip_update, revenue_update=revenue_update,
            sender=lambda card: send_flex(card, environ=env),
            last_valid_reader=lambda module: _last_valid_date(db_path, module),
            target_count=target_count,
            upstream_gate=upstream_gate,
            current_data_reader=lambda module, expected: _current_sync_summary(
                db_path, f10_path, module, expected),
            prior_chip_reader=lambda day: _prior_chip_summary(db_path, f10_path, day),
        )
    except BaseException as exc:
        print(f"[MARKET DATA MAINT] isolated failure type={type(exc).__name__}", flush=True)
        return "isolated_failure"
