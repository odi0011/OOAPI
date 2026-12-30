"""轻量内置调度器：按北京时间检查定时测试/签到触发点。"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any

from . import db, db_maintenance, retention, service
from .db import TZ
from .hosting import degraded as hosting_degraded
from .hosting import ledger as hosting_ledger

log = logging.getLogger("signin_panel.scheduler")

DEGRADED_EVAL_INTERVAL = 600.0
HOLD_CLEANUP_INTERVAL = 3600.0
WAL_CHECKPOINT_INTERVAL = db_maintenance.WAL_CHECKPOINT_INTERVAL
INTEGRITY_CHECK_INTERVAL = db_maintenance.INTEGRITY_CHECK_INTERVAL
HEARTBEAT_STALE_SEC = 60.0
HEARTBEAT_GRACE_SEC = 30.0
process_started_at = time.time()
last_tick_at: float | None = None
last_tick_ok_at: float | None = None
_stop_event = threading.Event()
_thread: threading.Thread | None = None
_last_cleanup = 0.0
_last_hold_cleanup = 0.0
_last_minute: datetime | None = None
_last_degraded_eval = 0.0
_last_wal_checkpoint = 0.0
_last_integrity_check = 0.0
_loop_lock = threading.Lock()


def due(rule: dict[str, Any], now: datetime) -> bool:
    if not rule["enabled"] or now.isoweekday() not in rule["weekdays"]:
        return False
    if rule["mode"] == "daily":
        return now.strftime("%H:%M") in rule["times"]
    hour, minute = map(int, rule["start"].split(":"))
    elapsed = (now.hour - hour) * 60 + now.minute - minute
    return elapsed >= 0 and elapsed % rule["interval"] == 0


def _next_slot(rule: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    if not rule["enabled"]:
        return None
    for offset in range(8):
        day = (now + timedelta(days=offset)).date()
        if day.isoweekday() not in rule["weekdays"]:
            continue
        times = rule["times"]
        if rule["mode"] == "interval":
            h, m = map(int, rule["start"].split(":"))
            earliest = now.hour * 60 + now.minute + 1 if not offset else 0
            earliest = max(earliest, h * 60 + m)
            minute = earliest + (h * 60 + m - earliest) % rule["interval"]
            if minute >= 1440:
                continue
            times = [f"{minute // 60:02d}:{minute % 60:02d}"]
        for slot in times:
            hour, minute = map(int, slot.split(":"))
            candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)
            if candidate > now:
                if offset == 0:
                    label = "今天"
                elif offset == 1:
                    label = "明天"
                else:
                    label = candidate.strftime("%m-%d")
                return {
                    "display": f"{label} {slot}",
                    "datetime": candidate.strftime("%Y-%m-%d %H:%M"),
                    "slot": slot,
                }
    return None


def next_run_info(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    if settings is None:
        settings = db.load_settings()
    now = db.now_cn()
    return {
        "now": now.strftime("%Y-%m-%d %H:%M:%S"),
        "next_checkin": _next_slot(db.effective_rule(settings, {}, "checkin"), now),
        "next_test": _next_slot(db.effective_rule(settings, {}, "test"), now),
    }


_image_running = set()
_image_lock = threading.Lock()


def _image_worker(aid, rule):
    try:
        from .main import ImageProbe, _run_image_probe
        _run_image_probe(aid, ImageProbe(model=rule["model"], prompt=rule["prompt"]), trigger="schedule")
    except Exception as exc:
        log.warning("定时生图账户 %s: %s", aid, getattr(exc, "status_code", type(exc).__name__))
    finally:
        with _image_lock:
            _image_running.discard(aid)


def _image_slot(account, now, settings=None):
    if account["app"] != db.OPENAI_APP or account["profile"].get("official_auth_mode") != "chatgpt_oauth":
        return
    aid = account["id"]
    rule = db.image_rule(account["rules"].get("image") or (settings or {}).get("image_rule"))
    # Continuous intervals across midnight, staggered by account.
    if not rule["enabled"] or (int(now.timestamp() // 60) - aid * 37) % rule["interval"]:
        return
    if db.reauth_backoff_active(aid):
        return
    if not db.official_keys_enabled():
        return
    with _image_lock:
        if aid in _image_running or not db.claim_schedule_mark(aid, "image", now.strftime("%Y-%m-%d"), now.strftime("%H:%M")):
            return
        _image_running.add(aid)
    if not account["rules"].get("image") and settings and settings.get("image_prompts"):
        rule["prompt"] = db.pick_prompt(settings, "image")
    threading.Thread(target=_image_worker, args=(aid, rule), daemon=True).start()


def _run_slots(settings: dict[str, Any], now: datetime) -> None:
    day = now.strftime("%Y-%m-%d")
    slot = now.strftime("%H:%M")
    accounts = db.scheduling_accounts()
    for account in accounts:
        try:
            _image_slot(account, now, settings)
        except Exception as exc:
            log.warning("定时生图调度异常 %s", type(exc).__name__)
    for kind in ("checkin", "test"):
        pending: list[int] = []
        for account in accounts:
            if kind == "checkin" and not account.get("checkin_supported", True):
                continue
            rule = db.effective_rule(settings, account, kind)
            if not due(rule, now):
                continue
            aid = account["id"]
            if db.reauth_backoff_active(aid):
                continue
            if kind == 'test' and rule.get('test_type') == 'model':
                selected = rule.get('model') or (account.get('profile') or {}).get('selected_model')
                if db.model_backoff(aid, str(selected or '')):
                    continue
            if kind == "checkin" and rule.get("skip_checked") and (db.get_account(aid) or {}).get("checked_today"):
                continue
            if db.claim_schedule_mark(aid, kind, day, slot):
                pending.append(aid)
        if pending:
            log.info("定时触发 %s（%s），账户: %s", kind, slot, pending)
            service.run_accounts_async(pending, kind, trigger="schedule")


def _mature_pending(now: datetime | None = None) -> int:
    """Mature due hosting ledger rows; skip locking when nothing is due."""
    target_now = now or db.now_cn()
    try:
        with db.db() as conn:
            cutoff = hosting_ledger._timestamp(target_now, "now")
            due_rows = conn.execute(
                "SELECT DISTINCT owner FROM hosting_ledger "
                "WHERE state='pending' AND available_at IS NOT NULL AND available_at<>'' AND available_at<=?",
                (cutoff,),
            ).fetchall()
            if not due_rows:
                return 0
            scopes = [("user", int(row[0])) for row in due_rows if row[0] is not None]
            scopes.append(("hosting_mature", 0))
            db.pg.lock_scope(conn, *scopes)
            matured = hosting_ledger.mature_pending(conn, now=target_now)
    except Exception as exc:
        log.warning("托管收益到期入账失败: %s", type(exc).__name__)
        return 0
    if matured > 0:
        log.info("托管收益到期入账 %d 笔", matured)
    return matured


def _run_degraded_evaluation(now: datetime | None = None) -> list[dict[str, Any]]:
    """Run hosting degraded evaluation in an independent immediate transaction."""
    try:
        with db.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changes = hosting_degraded.evaluate_all(
                conn, now=now or db.now_cn()
            )
    except Exception as exc:
        log.warning("托管自动降权评估失败: %s", type(exc).__name__)
        return []
    if changes:
        log.info("托管自动降权评估变更 %d 项", len(changes))
    return changes


def _evaluate_degraded_throttled(
    now: datetime | None = None, *, now_ts: float | None = None
) -> list[dict[str, Any]]:
    """Evaluate degraded accounts at most once per interval (default 10 min)."""
    global _last_degraded_eval
    current = time.time() if now_ts is None else float(now_ts)
    if _last_degraded_eval and current - _last_degraded_eval < DEGRADED_EVAL_INTERVAL:
        return []
    _last_degraded_eval = current
    return _run_degraded_evaluation(now)


def _run_wal_checkpoint() -> dict[str, Any]:
    """Best-effort bounded WAL checkpoint for the main/community databases."""
    results: dict[str, Any] = {}
    try:
        results = db_maintenance.checkpoint_all_wals()
    except Exception as exc:
        log.warning("WAL checkpoint 失败: %s", type(exc).__name__)
        return {"ok": False}
    for label, result in results.items():
        if isinstance(result, dict) and not result.get("ok"):
            log.warning(
                "WAL checkpoint 未完成: %s busy=%s",
                label,
                result.get("busy", 0),
            )
    return results


def _run_integrity_check(now: datetime | None = None) -> dict[str, Any]:
    """Run daily integrity/foreign-key checks, cache result and never raise."""
    try:
        result = db_maintenance.run_integrity_check(now)
    except Exception as exc:
        log.warning("数据库完整性检查失败: %s", type(exc).__name__)
        return {"ok": False, "failures": ["check_failed"]}
    if not result.get("ok"):
        log.warning(
            "数据库完整性检查发现异常: %s",
            "; ".join(str(item) for item in result.get("failures") or [])[:300],
        )
    return result


def tick(now: datetime | None = None) -> None:
    """Run due slots for the current minute plus recently missed minutes.

    A short pause or SQLite lock can make the loop skip past the minute that
    matched a rule. Replaying the bounded recent window uses the existing
    atomic schedule_marks table, so a slot can still fire at most once.
    """
    global _last_cleanup, _last_hold_cleanup, _last_minute, last_tick_at, last_tick_ok_at
    global _last_wal_checkpoint, _last_integrity_check
    last_tick_at = time.time()
    now = now or db.now_cn()
    _mature_pending(now)
    _evaluate_degraded_throttled(now)
    current = now.replace(second=0, microsecond=0)
    minutes = [current]
    if _last_minute is not None and current > _last_minute:
        delta = int((current - _last_minute).total_seconds() // 60)
        if delta > 1:
            minutes = [
                current - timedelta(minutes=back)
                for back in range(min(delta - 1, 15), 0, -1)
            ] + minutes
    settings = db.load_settings()
    for minute in minutes:
        _run_slots(settings, minute)
    _last_minute = current

    if time.time() - _last_cleanup > 6 * 3600:
        try:
            db.cleanup_marks(7, now=now)
        except Exception as exc:
            log.warning("清理调度标记失败: %s", exc)
        try:
            retention.run_retention(now)
        except Exception as exc:
            log.warning("数据保留清理失败: %s", exc)
        _last_cleanup = time.time()
    hold_cleanup_now = time.time()
    if hold_cleanup_now - _last_hold_cleanup >= HOLD_CLEANUP_INTERVAL:
        try:
            deleted = retention.cleanup_expired_holds(now)
            deleted_total = sum(int(value) for value in deleted.values())
            if deleted_total > 0:
                log.info("过期 hold 清理 %d 行", deleted_total)
        except Exception as exc:
            log.warning("过期 hold 清理失败: %s", exc)
        _last_hold_cleanup = hold_cleanup_now
    maintenance_now = time.time()
    if maintenance_now - _last_wal_checkpoint >= WAL_CHECKPOINT_INTERVAL:
        try:
            _run_wal_checkpoint()
        except Exception as exc:
            log.warning("WAL checkpoint 失败: %s", type(exc).__name__)
        _last_wal_checkpoint = maintenance_now
    if maintenance_now - _last_integrity_check >= INTEGRITY_CHECK_INTERVAL:
        try:
            _run_integrity_check(now)
        except Exception as exc:
            log.warning("数据库完整性检查失败: %s", type(exc).__name__)
        _last_integrity_check = maintenance_now
    last_tick_ok_at = time.time()


def _loop() -> None:
    log.info("内置调度器已启动")
    while not _stop_event.wait(8.0):
        try:
            with _loop_lock:
                tick()
        except Exception as exc:
            log.error("调度循环异常: %s", exc)


def start_scheduler() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _mature_pending()
    _stop_event.clear()
    _thread = threading.Thread(target=_loop, name="signin-scheduler", daemon=True)
    _thread.start()


def stop_scheduler() -> None:
    _stop_event.set()
    if _thread is not None:
        _thread.join(timeout=3.0)


def scheduler_alive() -> bool:
    return _thread is not None and _thread.is_alive()


def scheduler_status(now: float | None = None) -> dict[str, Any]:
    """Return in-process scheduler liveness and heartbeat ages in seconds."""
    current = time.time() if now is None else float(now)
    return {
        "alive": scheduler_alive(),
        "last_tick_age_sec": (
            None if last_tick_at is None
            else max(0.0, current - last_tick_at)
        ),
        "last_ok_age_sec": (
            None if last_tick_ok_at is None
            else max(0.0, current - last_tick_ok_at)
        ),
    }


def scheduler_healthy(
    now: float | None = None, status: dict[str, Any] | None = None
) -> bool:
    """Whether the scheduler thread is alive with a fresh heartbeat."""
    current = time.time() if now is None else float(now)
    if status is None:
        status = scheduler_status(current)
    if not status["alive"]:
        return False
    if current - process_started_at <= HEARTBEAT_GRACE_SEC:
        return True
    age = status["last_tick_age_sec"]
    return age is not None and age <= HEARTBEAT_STALE_SEC
