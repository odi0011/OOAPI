"""任务执行层：风控重试/冷却、代理轮换、流式进度与运行记录。"""

from __future__ import annotations

import json
import logging
import queue
import random
import threading
import time
import traceback
from .gateway_errors import redact_text
from typing import Any, Iterator

from . import chat, db, providers, test_feed

log = logging.getLogger("signin_panel.service")

_locks_guard = threading.Lock()
_account_locks: dict[int, threading.RLock] = {}
_pace_guard = threading.Lock()
_app_pace_locks: dict[str, threading.Lock] = {}
_last_app_start: dict[str, float] = {}

RETRYABLE_RESULTS = ("RATE_LIMITED", "TIMEOUT", "NETWORK")
REAUTH_REQUIRED_RESULT = "REAUTH_REQUIRED"
_REAUTH_SAFE_CODES = frozenset({
    "official_reauth_required",
    "subscription_reauth_required",
    "token_revoked",
    "token_invalidated",
    "refresh_token_invalidated",
    "refresh_token_reused",
    "refresh_token_expired",
})
_REAUTH_MESSAGE_MARKERS = ("订阅授权已失效", "需要重新登录", "重新授权")


def _has_auto_relogin(credential: dict[str, Any]) -> bool:
    email = str(credential.get("login_email") or credential.get("email") or "").strip()
    return bool(email and credential.get("login_password") and credential.get("totp_secret"))


def _reauth_reason_code(details: dict[str, Any], secret: dict[str, Any]) -> str:
    for key in ("upstream_code", "reauth_reason", "code", "reason_code", "error_code", "reason"):
        code = str(details.get(key) or "").strip().lower()
        if code in _REAUTH_SAFE_CODES:
            return code
    profile = secret.get("profile") or {}
    code = str(profile.get("official_reauth_reason") or "").strip().lower()
    if code in _REAUTH_SAFE_CODES:
        return code
    return "official_reauth_required"


def _is_reauth_required_failure(outcome: dict[str, Any], secret: dict[str, Any]) -> bool:
    if outcome.get("status") != "failed":
        return False
    if str(outcome.get("result") or "").strip().lower() in _REAUTH_SAFE_CODES:
        return True
    details = outcome.get("details") if isinstance(outcome.get("details"), dict) else {}
    for key in ("code", "upstream_code", "reason_code", "error_code", "reauth_reason", "reason"):
        code = str(details.get(key) or "").strip().lower()
        if code in _REAUTH_SAFE_CODES:
            return True
    if details.get("official_reauth_required"):
        return True
    if secret.get("app") != db.OPENAI_APP:
        return False
    profile = secret.get("profile") or {}
    if profile.get("official_reauth_required"):
        return True
    if str(profile.get("official_reauth_reason") or "").strip().lower() in _REAUTH_SAFE_CODES:
        return True
    if str(details.get("browser_code") or "").strip().lower() == "browser_login_unavailable":
        return True
    message = str(outcome.get("message") or details.get("error") or "")
    if any(marker in message for marker in _REAUTH_MESSAGE_MARKERS):
        return not _has_auto_relogin(secret.get("credential") or {})
    return False


def _lock_for(account_id: int) -> threading.RLock:
    with _locks_guard:
        lock = _account_locks.get(account_id)
        if lock is None:
            lock = threading.RLock()
            _account_locks[account_id] = lock
        return lock


def _app_lock(app: str) -> threading.Lock:
    with _pace_guard:
        lock = _app_pace_locks.get(app)
        if lock is None:
            lock = threading.Lock()
            _app_pace_locks[app] = lock
        return lock


def _normalize_kind(kind: str) -> str:
    if kind not in ("test", "checkin"):
        raise ValueError("任务类型只能是 test 或 checkin")
    return kind


def _mask_proxy(proxy: str | None) -> str:
    if not proxy:
        return "直连"
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(proxy)
        host = parts.hostname or "proxy"
        port = f":{parts.port}" if parts.port else ""
        auth = "***@" if parts.username or parts.password else ""
        return f"{parts.scheme}://{auth}{host}{port}"
    except Exception:
        return "代理"


def _pace_app(app: str, risk: dict[str, Any]) -> None:
    interval = float(risk.get("min_interval_sec") or 0)
    if interval <= 0:
        return
    jitter = float(risk.get("jitter_sec") or 0)
    lock = _app_lock(app)
    with lock:
        last = _last_app_start.get(app, 0.0)
        wait = last + interval + random.uniform(0, jitter) - time.monotonic()
        if wait > 0:
            time.sleep(min(wait, interval + jitter + 1))
        _last_app_start[app] = time.monotonic()


def _descriptor_template(settings: dict[str, Any], app: str) -> str:
    per_app = (settings.get("test_descriptions") or {}).get(app)
    if isinstance(per_app, str) and per_app.strip():
        return per_app.strip()
    return str(settings.get("test_description") or "").strip()


def _format_message(
    kind: str,
    app: str,
    account_name: str,
    raw_message: str,
    settings: dict[str, Any],
) -> tuple[str, str]:
    if kind != "test":
        return raw_message, raw_message
    template = _descriptor_template(settings, app)
    if not template:
        return raw_message, ""
    app_short = (providers.APPS.get(app) or {}).get("short") or app
    formatted = template.replace("{app}", app_short).replace("{name}", account_name)
    if "{message}" in formatted:
        final = formatted.replace("{message}", raw_message)
    else:
        final = formatted.rstrip() + " " + raw_message
    return final, template


def _extract_credits(details: dict[str, Any]) -> int | float | None:
    for key in ("credits", "credit", "quota_awarded", "today_credit", "todayCredit", "reward_credits"):
        value = details.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


def _finish_metrics(
    outcome: dict[str, Any], metrics: dict[str, Any]
) -> None:
    details = outcome.get("details")
    if not isinstance(details, dict):
        details = {}
        outcome["details"] = details
    existing = details.get("metrics") if isinstance(details.get("metrics"), dict) else {}
    merged = {
        "requests": int(metrics.get("requests") or existing.get("requests") or 0),
        "bytes": int(metrics.get("bytes") or existing.get("bytes") or 0),
        "tokens": int(metrics.get("tokens") or existing.get("tokens") or 0),
        "latency_ms": int(metrics.get("latency_ms") or existing.get("latency_ms") or 0),
    }
    credits = existing.get("credits")
    if credits is None:
        credits = _extract_credits(details)
    if credits is not None:
        merged["credits"] = credits
    details["metrics"] = merged
    for key in ("requests", "bytes", "tokens", "latency_ms"):
        metrics[key] = merged[key]
    if credits is not None:
        metrics["credits"] = credits


def _emit_chunks(progress: Any, message: str) -> None:
    if progress is None or not message:
        return
    chunk_size = 18
    for index in range(0, len(message), chunk_size):
        progress({"type": "chunk", "text": message[index : index + chunk_size]})
        time.sleep(0.012)


def _model_test(secret: dict[str, Any], settings: dict[str, Any], rule: dict[str, Any], metrics: dict[str, Any], progress=None) -> dict[str, Any]:
    account_id = secret["id"]
    prompt = rule.get("prompt") or db.pick_prompt(settings, "chat")
    model = rule.get("model") or secret["profile"].get("selected_model")
    if model and model.lower().split("/")[-1].startswith("gpt-image-"):
        model = None
    details = {"prompt": prompt, "model": model, "mode": "regular"}
    try:
        holds = db.active_model_holds(account_id)
        if model in holds:
            raise chat.ChatError("所选模型正在冷却", result="COOLDOWN",
                                 details={"terminal": True, "cooldown_until": holds[model]["until"]})
        if not model:
            rows = chat.fetch_models_for_account(account_id)
            model = next((row["id"] for row in rows if row["id"] not in holds
                          and row.get("kind") != "image"
                          and not row["id"].lower().split("/")[-1].startswith("gpt-image-")
                          and (secret["app"] != db.OPENAI_APP or
                               not row["id"].lower().startswith(("gpt-image-", "dot")))), None)
            if not model:
                raise chat.ChatError("暂无可用测试模型", result="COOLDOWN", details={"terminal": True})
            details["model"] = model
        if secret["app"] == db.OPENAI_APP and model.lower().startswith("gpt-image-"):
            raise chat.ChatError("生图模型仅支持手动测试")
        if progress:
            progress({"type":"model", "model":model})
        pieces = []
        for event in chat.chat_stream_for_account(account_id, model, prompt):
            if event["type"] == "request":
                metrics["requests"] = metrics.get("requests", 0) + 1
            elif event["type"] == "delta":
                pieces.append(event["text"])
                if progress:
                    progress({"type":"chunk", "text":event["text"]})
            elif event["type"] == "usage":
                details["metrics"] = {"tokens": event.get("tokens"), "credits": event.get("credits"), "requests": 1}
        response = "".join(pieces).strip()
        if not response:
            raise chat.ChatError("模型未返回内容")
        details["response"] = response
        return {"status": "success", "result": "OK", "message": response, "details": details}
    except chat.ChatError as exc:
        if db.auth_failure(exc.result, exc.message, exc.details):
            exc.details.update(terminal=True)
        until = db.cool_on_error(account_id, model, exc)
        if until:
            exc.details.update(terminal=True, cooldown_until=until)
            if exc.result == "ERROR":
                exc.result = "RATE_LIMITED" if "429" in exc.message else "NO_ENTITLEMENT"
        if exc.details.get('terminal'):
            status = 'info' if exc.result in ('BUSY', 'COOLDOWN') else 'failed'
            raise providers.ProviderError(exc.message, status=status, result=exc.result, details={**details, **exc.details}) from None
        if exc.result == "NETWORK":
            raise providers.ProviderError(exc.message, result="NETWORK", details={**details, **exc.details}) from None
        if "HTTP 429" in exc.message:
            raise providers.ProviderError(exc.message, result="RATE_LIMITED", details={**details, **exc.details}) from None
        if any(marker in exc.message for marker in ("HTTP 5", "ConnectError", "Timeout", "ProxyError")):
            details["retryable"] = True
        raise providers.ProviderError(exc.message, result="ERROR", details={**details, **exc.details}) from None


def _run_with_risk(
    secret: dict[str, Any],
    kind: str,
    settings: dict[str, Any],
    progress: Any,
) -> tuple[dict[str, Any], int, list[dict[str, Any]]]:
    app = secret["app"]
    account_id = int(secret["id"])
    risk = db.resolve_risk(settings, app)
    rule = db.effective_rule(settings, secret, kind)
    risk.update(rule.get("risk") or {})
    enabled = bool(risk.get("enabled", True))
    max_retries = int(risk.get("max_retries") or 0) if enabled else 0
    base_delay = float(risk.get("retry_base_sec") or 0)
    max_delay = float(risk.get("retry_max_sec") or 0)
    jitter = float(risk.get("jitter_sec") or 0)
    timeout = float(risk.get("timeout_sec") or 20)
    proxies = db.resolve_proxies(settings, app, secret["profile"])
    if not proxies and db.proxy_required(app, secret["profile"]):
        return {"status":"failed", "result":"NETWORK", "message":"代理节点不可用，请重新选择",
                "details":{"attempts":0, "metrics":{}}}, 0, []
    metrics: dict[str, Any] = {}
    risk_events: list[dict[str, Any]] = []
    attempts = 0
    outcome: dict[str, Any] | None = None
    last_error: providers.ProviderError | None = None

    while attempts <= max_retries:
        attempts += 1
        proxy = proxies[(attempts - 1) % len(proxies)] if proxies else None
        if progress is not None:
            progress(
                {
                    "type": "progress",
                    "stage": "attempt",
                    "message": f"第 {attempts}/{max_retries + 1} 次尝试 · 出口 {_mask_proxy(proxy)}",
                }
            )
        try:
            if kind == "test" and rule.get("test_type") == "model":
                with chat.job_transport(proxy, timeout):
                    outcome = _model_test(secret, settings, rule, metrics, progress)
                break
            if app == db.OPENAI_APP and kind == "test":
                try:
                    rows = chat.fetch_models_for_account(account_id, force=True)
                except chat.ChatError as exc:
                    raise providers.ProviderError(exc.message, result=exc.result, details=exc.details) from None
                metrics["requests"] = 1
                outcome = {"status": "success", "result": "OK", "message": "账户连接正常",
                           "details": {"model_count": len(rows)}}
                break
            outcome = providers.run_provider(
                kind,
                app,
                secret["credential"],
                secret["profile"],
                progress=progress,
                proxy=proxy,
                timeout=timeout,
                metrics=metrics,
            )
            cred_patch = outcome.pop("_credential_patch", None)
            prof_patch = outcome.pop("_profile_patch", None)
            if isinstance(cred_patch, dict) or isinstance(prof_patch, dict):
                next_cred = {**secret["credential"], **cred_patch} if isinstance(cred_patch, dict) else None
                next_prof = {**secret["profile"], **prof_patch} if isinstance(prof_patch, dict) else None
                db.update_account(secret["id"], credential=next_cred, profile=next_prof)
                if next_cred is not None:
                    secret["credential"] = next_cred
                if next_prof is not None:
                    secret["profile"] = next_prof
            break
        except providers.ProviderError as exc:
            last_error = exc
            details = exc.details or {}
            retryable = bool(
                details.get("retryable")
                or exc.result in RETRYABLE_RESULTS
                or (isinstance(details.get("http"), int) and details["http"] >= 500)
            )
            if exc.result == "RISK_REJECTED" or details.get("terminal"):
                retryable = False
            if retryable and attempts <= max_retries:
                delay = min(max_delay, base_delay * (2 ** (attempts - 1))) if base_delay > 0 else 0
                delay = min(max_delay, delay * random.uniform(0.75, 1.25)) + (
                    random.uniform(0, jitter) if jitter > 0 else 0
                )
                risk_events.append(
                    {
                        "attempt": attempts,
                        "result": exc.result,
                        "message": exc.message[:160],
                        "wait_sec": round(delay, 2),
                        "proxy": _mask_proxy(proxy),
                    }
                )
                if progress is not None:
                    progress(
                        {
                            "type": "progress",
                            "stage": "retry",
                            "message": f"触发风控/限流，{delay:.1f}s 后重试（{attempts}/{max_retries}）",
                        }
                    )
                time.sleep(max(0.0, delay))
                continue
            break
        except Exception as exc:
            log.error("执行 %s/%s %s 失败: %s", app, secret.get("name"), kind, redact_text(exc))
            log.error(redact_text(traceback.format_exc()))
            last_error = providers.ProviderError(
                f"内部错误（{type(exc).__name__}）", result="ERROR"
            )
            break

    if outcome is None and last_error is not None:
        outcome = {
            "status": last_error.status,
            "result": last_error.result,
            "message": last_error.message,
            "details": dict(last_error.details or {}),
        }
    if outcome is None:
        outcome = {
            "status": "failed",
            "result": "ERROR",
            "message": "执行失败",
            "details": {},
        }
    if risk_events:
        outcome["details"]["risk_events"] = risk_events
        outcome["details"]["attempts"] = attempts
    outcome["details"].setdefault("attempts", attempts)
    _finish_metrics(outcome, metrics)
    return outcome, attempts, risk_events


def run_account_job(
    account_id: int,
    kind: str,
    trigger: str = "manual",
    *,
    progress: Any = None,
) -> dict[str, Any] | None:
    """执行一次测试或签到，永不抛出业务异常；账户不存在返回 None。"""
    kind = _normalize_kind(kind)
    with _lock_for(account_id):
        secret = db.get_account_secret(account_id)
        if secret is None:
            return None
        app = secret["app"]
        account_name = secret["name"]
        account_label = f"{app}/{account_name}(#{account_id})"
        settings = db.load_settings()
        risk = db.resolve_risk(settings, app)
        rule = db.effective_rule(settings, secret, kind)
        risk.update(rule.get("risk") or {})
        run_kind = "chat" if kind == "test" and rule.get("test_type") == "model" else kind
        if kind == "test" and rule.get("description"):
            settings["test_descriptions"][app] = rule["description"]
        started_monotonic = time.monotonic()
        started_wall = time.time()

        cooldown = db.get_cooldown(account_id)
        reauth_cooldown = db.is_reauth_cooldown(cooldown)
        if trigger == "schedule" and reauth_cooldown and cooldown["until_ts"] > started_wall:
            return None

        if progress is not None:
            progress(
                {
                    "type": "start",
                    "account_id": account_id,
                    "app": app,
                    "kind": kind,
                    "message": "开始执行",
                }
            )

        if (cooldown and cooldown["until_ts"] > started_wall and not reauth_cooldown
                and bool(risk.get("enabled", True))):
            remaining = max(1, int(cooldown["until_ts"] - started_wall))
            reason = cooldown.get("reason") or "触发上游风控"
            message = f"风控冷却中，剩余 {remaining} 秒（{reason}）"
            outcome: dict[str, Any] = {
                "status": "info",
                "result": "COOLDOWN",
                "message": message,
                "details": {
                    "cooldown_until": cooldown["until_ts"],
                    "cooldown_reason": reason,
                    "attempts": 0,
                    "metrics": {"tokens": 0, "requests": 0, "bytes": 0, "latency_ms": 0},
                },
            }
            if trigger != "schedule":
                _emit_chunks(progress, message)
            duration_ms = int((time.monotonic() - started_monotonic) * 1000)
            run = db.insert_run(
                account_id,
                kind,
                trigger,
                outcome["status"],
                outcome["result"],
                outcome["message"],
                outcome["details"],
                duration_ms,
            )
            log.info("[%s] %s %s -> %s/%s: %s", trigger, account_label, kind, run["status"], run["result"], run["message"])
            return run

        if bool(risk.get("enabled", True)):
            _pace_app(app, risk)

        outcome, attempts, risk_events = _run_with_risk(secret, kind, settings, progress)
        details = outcome["details"]
        if (run_kind == "chat" and not details.get("metrics", {}).get("requests")
                and not db.auth_failure(outcome.get("result"), outcome.get("message"), details)):
            run_kind = "test"
        raw_message = str(outcome.get("message") or "")

        reauth_required = _is_reauth_required_failure(outcome, secret)
        if reauth_required:
            outcome["result"] = REAUTH_REQUIRED_RESULT
            reason_code = _reauth_reason_code(details, secret)
            details["reauth_reason_code"] = reason_code
            backoff = db.record_reauth_failure(account_id, reason_code)
            details["cooldown_until"] = backoff["until_ts"]
            details["cooldown_reason"] = backoff["reason"]
            details["reauth_failures"] = backoff["failures"]
            details["reauth_backoff_sec"] = backoff["seconds"]
            if backoff["entered"]:
                log.warning(
                    "账户 #%s 需要重新登录，进入退避冷却 %d 秒（%.1f 小时）: %s",
                    account_id,
                    backoff["seconds"],
                    backoff["seconds"] / 3600,
                    reason_code,
                )
        elif outcome.get("status") == "failed" or outcome.get("result") in (
            "RATE_LIMITED",
            "RISK_REJECTED",
            "FORBIDDEN",
        ):
            cooldown_sec = float(risk.get("cooldown_sec") or 0) if bool(risk.get("enabled", True)) else 0
            risk_flag = bool(details.get("risk")) or outcome.get("result") in (
                "RATE_LIMITED",
                "RISK_REJECTED",
            )
            if risk_flag and cooldown_sec > 0 and not details.get('cooldown_until'):
                reason = str(details.get("cooldown_reason") or raw_message[:120])
                until = time.time() + cooldown_sec
                db.set_cooldown(account_id, until, reason)
                details["cooldown_until"] = until
                details["cooldown_reason"] = reason
                if outcome.get("status") != "failed":
                    outcome["status"] = "failed"
        elif outcome.get("status") in ("success", "already"):
            db.clear_cooldown(account_id)

        display_message, template = _format_message(kind, app, account_name, raw_message, settings)
        if template:
            details["description"] = template
            details["raw_message"] = raw_message
        if outcome.get("status") == "failed" and outcome.get("result") == "RISK_REJECTED":
            cooldown_until = details.get("cooldown_until")
            if cooldown_until:
                details["recovery"] = "风控冷却中，可在详情中重置设备或等待冷却结束"
        outcome["message"] = display_message

        if run_kind != "chat" and trigger != "schedule":
            _emit_chunks(progress, display_message)
        duration_ms = int((time.monotonic() - started_monotonic) * 1000)
        details["duration_ms"] = duration_ms
        details["finished_ts"] = time.time()
        run = db.insert_run(
            account_id,
            run_kind,
            trigger,
            str(outcome.get("status") or "failed"),
            str(outcome.get("result") or "ERROR"),
            display_message,
            details,
            duration_ms,
        )
        log.info(
            "[%s] %s %s -> %s/%s: %s",
            trigger,
            account_label,
            kind,
            run["status"],
            run["result"],
            run["message"],
        )
        return run


def _broadcast_test(aid, trigger):
    preview = ""
    model = None
    run = None

    def progress(event):
        nonlocal preview, model
        if event.get("type") == "model":
            model = event["model"]
        elif event.get("stage") == "attempt":
            preview = ""
        elif event.get("type") == "chunk" and len(preview) < 400:
            preview += str(event.get("text") or "")[:400-len(preview)]
        else:
            return
        test_feed.publish(aid, preview, model=model)

    test_feed.publish(aid, "")
    try:
        run = run_account_job(aid, "test", trigger, progress=progress)
    finally:
        run = run or {}
        response = (run.get("details") or {}).get("response") if run.get("status") != "failed" else None
        test_feed.publish(aid, str(response or run.get("message") or "测试未完成"), True, run.get("id"),
                          model or (run.get("details") or {}).get("model"), run=run)


def run_accounts_async(
    account_ids: list[int], kind: str, trigger: str = "manual"
) -> int:
    """按应用分组在后台串行执行，跨应用并行；同应用内遵守风控节流。"""
    kind = _normalize_kind(kind)
    ids = list(dict.fromkeys(int(i) for i in account_ids))
    groups: dict[str, list[int]] = {}
    for aid in ids:
        account = db.get_account(aid)
        if account is None:
            continue
        groups.setdefault(account["app"], []).append(aid)

    def _worker(app_ids: list[int]) -> None:
        for aid in app_ids:
            try:
                if trigger == "schedule" and (not db.can_run_scheduled(aid) or db.reauth_backoff_active(aid)):
                    continue
                if kind == "test":
                    _broadcast_test(aid, trigger)
                else:
                    run_account_job(aid, kind, trigger)
            except Exception as exc:  # 清理阶段兜底
                log.error("后台任务异常 account=%s kind=%s: %s", aid, kind, redact_text(exc))

    for app_ids in groups.values():
        threading.Thread(
            target=_worker,
            args=(app_ids,),
            name=f"signin-{kind}-{app_ids[0]}",
            daemon=True,
        ).start()
    return sum(len(v) for v in groups.values())


def stream_account_job(
    account_id: int, kind: str, trigger: str = "manual"
) -> Iterator[str]:
    """以 SSE 形式流式输出执行进度、响应片段与最终结果。"""
    kind = _normalize_kind(kind)
    events: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def emit(event: dict[str, Any]) -> None:
        events.put(event)

    def worker() -> None:
        try:
            run = run_account_job(account_id, kind, trigger, progress=emit)
            if run is None:
                events.put({"type": "error", "message": "账户不存在"})
            else:
                events.put({"type": "done", "run": run})
        except Exception as exc:
            log.error("流式任务异常 account=%s kind=%s: %s", account_id, kind, redact_text(exc))
            events.put({"type": "error", "message": f"执行失败（{type(exc).__name__}）"})
        finally:
            events.put(None)

    threading.Thread(
        target=worker,
        args=(),
        name=f"signin-{kind}-{account_id}-stream",
        daemon=True,
    ).start()

    while True:
        event = events.get()
        if event is None:
            break
        yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
