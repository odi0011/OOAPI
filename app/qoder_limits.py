"""Qoder chat failures can be nested JSON messages inside a successful SSE request."""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any


@dataclass(frozen=True)
class Notice:
    result: str
    message: str
    details: dict[str, Any]


def _seconds(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        try:
            seconds = parsedate_to_datetime(str(value)).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError):
            return 0
    return min(86400, math.ceil(seconds)) if math.isfinite(seconds) and seconds > 0 else 0


def classify(payload: Any, status: int = 200, retry_after: str | None = None) -> Notice | None:
    """Only examine the error envelope, never assistant output or arbitrary text."""
    codes = set()
    wait = _seconds(retry_after)
    queued = False
    failed = status >= 400
    details: dict[str, Any] = {"terminal": True}
    pending = [payload]
    for _ in range(20):
        if not pending:
            break
        obj = pending.pop()
        if isinstance(obj, str) and obj.lstrip().startswith('{'):
            try:
                obj = json.loads(obj)
            except (ValueError, RecursionError):
                continue
        if not isinstance(obj, dict):
            continue
        for key in ('code', 'errorCode', 'statusCodeValue'):
            code = str(obj.get(key, ''))
            if re.fullmatch(r'\d{1,8}', code):
                codes.add(int(code))
        failed |= obj.get('success') is False or bool(obj.get('error'))
        queued |= obj.get('isQueued') is True or obj.get('isQueued') == 'true'
        if re.fullmatch(r'p\d{1,2}', str(obj.get('queueType', ''))):
            details['queue_type'] = obj['queueType']
        if type(obj.get('queueCount')) is int and obj['queueCount'] >= 0:
            details['queue_count'] = obj['queueCount']
        for key in ('retryAfterSeconds', 'retryAfterSec', 'retryAfter', 'retry_after'):
            wait = max(wait, _seconds(obj.get(key)))
        if 'retryAfterMs' in obj:
            try:
                wait = max(wait, _seconds(float(obj['retryAfterMs']) / 1000))
            except (ValueError, TypeError, OverflowError):
                pass
        pending.extend(obj[key] for key in ('body', 'error', 'message', 'msg', 'data') if key in obj)
    if wait:
        details['retry_after_sec'] = wait
    if status >= 400:
        details['http'] = status
    if 10605 in codes or queued:
        if 10605 in codes:
            details['code'] = 10605
        parts = [str(details[k]) for k in ('code', 'queue_type') if k in details]
        suffix = f"（{' · '.join(parts)}）" if parts else ''
        return Notice('QUEUED', f'Qoder 上游排队中{suffix}，本次未获得回复', details)
    if 112 in codes:
        return Notice('NO_ENTITLEMENT', 'Qoder 当前模型权益不可用（112），请核对官方套餐与额度',
                      {**details, 'code': 112})
    if status == 429 or 429 in codes:
        return Notice('RATE_LIMITED', 'Qoder 请求频率受限（429）', {**details, 'code': 429})
    if status == 401 or 401 in codes:
        return Notice('AUTH_EXPIRED', 'Qoder 登录已失效（401），请重新登录', details)
    if status == 403 or 403 in codes:
        return Notice('FORBIDDEN', 'Qoder 拒绝本次请求（403），请在官方客户端核对访问权限', details)
    if failed or any(400 <= n <= 599 for n in codes):
        return Notice('ERROR', f'Qoder 上游请求失败（HTTP {status}）' if status >= 400 else 'Qoder 上游返回错误', details)
    return None


def delay(result: str, failures: int, configured: float, retry_after: int) -> int:
    if result == 'NO_ENTITLEMENT':
        minimum = 6 * 3600
    elif result in ('AUTH_EXPIRED', 'FORBIDDEN'):
        minimum = 3600
    elif result in ('QUEUED', 'RATE_LIMITED'):
        minimum = (600, 1800, 3600, 7200)[min(3, failures - 1)]
    else:
        return retry_after
    return max(minimum, math.ceil(configured), retry_after)
