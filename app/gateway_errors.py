'''Only fixed public messages may cross the gateway error boundary.'''
import re

_SECRET_HEADER_RE = re.compile(
    r"(?i)\b(?:authorization|proxy-authorization)\s*[:=]\s*"
    r"(?:(?:bearer|basic)\s+)?[^\s,;\"'}]+"
)
_SECRET_KV_RE = re.compile(
    r"(?i)\b(?:x-api-key|x-goog-api-key|x-api-token|api[-_]?key|access[-_]?token|"
    r"refresh[-_]?token|id[-_]?token|client[-_]?secret|password|passwd|secret|cookie|token)"
    r"\b[\"']?\s*[:=]\s*[\"']?[^\s,;\"'}]+"
)
_BEARER_RE = re.compile(r"(?i)\b(?:bearer|basic)\s+[^\s,;\"']+")
_SK_KEY_RE = re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9._-]{8,}")
_KNOWN_KEY_RE = re.compile(
    r"(?i)\b(?:gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|"
    r"ms-[A-Za-z0-9._-]{16,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"
)
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:key|token|api_key|access_token)=)[^&#\s]+")


def _replace_sk(match):
    token = match.group(0)
    # Masked display prefixes such as sk-od-abcdef...wxyz are not secrets.
    return token if "..." in token else "[redacted]"


def redact_text(value) -> str:
    """Remove credential-shaped substrings while preserving normal diagnostics."""
    text = "" if value is None else str(value)
    if not text:
        return text
    text = _SECRET_HEADER_RE.sub("[redacted]", text)
    text = _SECRET_KV_RE.sub("[redacted]", text)
    text = _BEARER_RE.sub("[redacted]", text)
    text = _SK_KEY_RE.sub(_replace_sk, text)
    text = _KNOWN_KEY_RE.sub("[redacted]", text)
    text = _QUERY_SECRET_RE.sub(lambda m: m.group(1) + "[redacted]", text)
    return text


def redact_strings(value, *, scrub=redact_text):
    """Recursively scrub string values in metadata snapshots without dropping keys."""
    if isinstance(value, dict):
        return {key: redact_strings(child, scrub=scrub) for key, child in value.items()}
    if isinstance(value, list):
        return [redact_strings(child, scrub=scrub) for child in value]
    if isinstance(value, tuple):
        return tuple(redact_strings(child, scrub=scrub) for child in value)
    if isinstance(value, str):
        return scrub(value)
    return value


def public_error(status, code=""):
    if code in ("upstream_balance", "upstream_quota"):
        return 503, "service_unavailable", "当前分组暂无可用账户，请稍后重试"
    if status == 401 and code in ("invalid_api_key", "missing_api_key"):
        return 401, "invalid_api_key", "API Key 无效或未提供"
    if status == 403 and code in ("key_disabled", "key_expired", "ip_not_allowed",
                                  "model_not_allowed", "user_disabled", "group_disabled"):
        return 403, "permission_denied", "无权访问此资源"
    if status == 402 and code != "image_upstream_error":
        return 402, "insufficient_quota", "可用额度不足"
    if status == 429:
        return 429, "rate_limit_exceeded", "请求过于频繁或已达到用量限制，请稍后重试"
    if status == 404 and code == "file_not_found":
        return 404, "file_not_found", "File not found or expired: file_id does not exist"
    if status == 404 and code in ("model_not_found", "key_not_found", "not_found"):
        return 404, "not_found", "请求的资源不存在"
    if status == 413:
        return 413, "request_too_large", "请求内容过大"
    if status == 400 and code == "unsupported_media":
        return 400, code, "当前模型无法处理该附件，请使用支持此格式的模型或改发文字、关键帧"
    if status == 400 and code == "context_length_exceeded":
        return 400, code, "请求超出模型长度限制，请减少输入或最大输出"
    if status == 400 and code == "policy_denied":
        return 400, code, "上游拒绝当前请求或调用渠道，请检查渠道授权"
    if status == 400 and code == "unsupported_request":
        return 400, code, "请求包含不支持的选项或工具；Dot 模型仅支持纯文本对话"
    if status == 502 and code == "dot_failed":
        return 502, code, "Dot 模型未能完成请求，请稍后重试"
    if status == 502 and code == "upstream_empty":
        return 502, code, "上游未返回正文或工具调用，本次未扣费"
    if status == 401 or code in ("no_group_members", "group_cooling", "account_suspended", "image_unavailable"):
        return 503, "service_unavailable", "当前分组暂无可用账户，请稍后重试"
    if status == 502:
        return 502, "bad_gateway", "服务响应异常，请稍后重试"
    if status == 422:
        return 422, "invalid_response", "响应不完整，请重试"
    if status == 400:
        return 400, "invalid_request_error", "请求参数不匹配，请检查模型、端点和请求参数"
    if status in (408, 504):
        return 504, "timeout", "请求超时，请稍后重试"
    return 503, "service_unavailable", "服务暂不可用，请稍后重试"


def redact_log(item):
    if item.get("error"):
        item["error"] = redact_text(item["error"])
    status = item.get("status_code") or 0
    if status >= 400:
        if item.get("status_label") == "参数不匹配":
            status = 400
        status, _, message = public_error(status)
        item.update(status_code=status, error=message, status_hint=message,
                    status_label={400:"参数不匹配", 402:"额度不足", 429:"请求限流",
                                  413:"请求过大", 422:"响应不完整", 502:"响应异常", 504:"请求超时"}.get(status, "服务暂不可用"))
    elif item.get("error"):
        item["error"] = "响应未完整结束"
    return item

