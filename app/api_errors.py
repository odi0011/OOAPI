"""Additive error envelope helpers for the panel's internal HTTP API.

Legacy clients read ``detail`` (string, object or FastAPI validation list).
Keep that field byte-for-byte compatible and add stable top-level fields:
``code``, ``message`` and ``request_id``. Gateway protocol errors are shaped
separately in ``gateway_protocols.format_protocol_error`` and never use this
envelope.
"""

from __future__ import annotations

import secrets
from typing import Any

from fastapi.responses import JSONResponse, Response

STATUS_ERROR_CODES: dict[int, str] = {
    400: "invalid_request",
    401: "unauthorized",
    402: "payment_required",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    406: "not_acceptable",
    408: "timeout",
    409: "conflict",
    410: "gone",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    501: "not_implemented",
    502: "bad_gateway",
    503: "service_unavailable",
    504: "gateway_timeout",
}

STATUS_MESSAGES: dict[int, str] = {
    400: "请求参数无效",
    401: "请先登录",
    402: "需要完成支付或充值",
    403: "无权执行此操作",
    404: "请求的资源不存在",
    405: "请求方法不允许",
    406: "无法接受请求的响应格式",
    408: "请求超时，请稍后重试",
    409: "资源状态冲突，请刷新后重试",
    410: "请求的资源已不存在",
    413: "请求内容过大",
    415: "不支持的媒体类型",
    422: "请求参数无效",
    429: "操作过于频繁，请稍后重试",
    500: "服务器内部错误，请稍后重试",
    501: "功能尚未实现",
    502: "服务响应异常，请稍后重试",
    503: "服务暂不可用，请稍后重试",
    504: "请求超时，请稍后重试",
}


def new_request_id() -> str:
    return "req_" + secrets.token_hex(8)


def request_id_for(request: Any) -> str:
    state = getattr(request, "state", None)
    value = getattr(state, "request_id", None) if state is not None else None
    return str(value) if value else new_request_id()


def code_for_status(status_code: int) -> str:
    try:
        status = int(status_code)
    except (TypeError, ValueError):
        status = 500
    return STATUS_ERROR_CODES.get(status, f"http_{status}")


def message_for_detail(detail: Any, status_code: int) -> str:
    if isinstance(detail, str) and detail.strip():
        return detail
    if isinstance(detail, dict):
        message = detail.get("message")
        if isinstance(message, str) and message.strip():
            return message
    if isinstance(detail, (list, tuple)):
        messages = [
            item.get("msg")
            for item in detail
            if isinstance(item, dict) and isinstance(item.get("msg"), str) and item.get("msg").strip()
        ]
        if messages:
            return "；".join(messages)
    try:
        status = int(status_code)
    except (TypeError, ValueError):
        status = 500
    return STATUS_MESSAGES.get(status, "请求失败")


def error_payload(
    detail: Any,
    status_code: int,
    *,
    request_id: str | None = None,
    code: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Build an additive error body while preserving ``detail`` unchanged."""
    payload: dict[str, Any] = {
        "detail": detail,
        "code": code or code_for_status(status_code),
        "message": message if isinstance(message, str) and message else message_for_detail(detail, status_code),
    }
    if request_id:
        payload["request_id"] = request_id
    return payload


def error_response(
    request: Any,
    status_code: int,
    detail: Any,
    *,
    headers: dict[str, str] | None = None,
    code: str | None = None,
    message: str | None = None,
) -> Response:
    request_id = request_id_for(request)
    response_headers = dict(headers or {})
    response_headers.setdefault("X-ODAI-Request-Id", request_id)
    if status_code in (204, 304):
        return Response(status_code=status_code, headers=response_headers)
    payload = error_payload(
        detail,
        status_code,
        request_id=request_id,
        code=code,
        message=message,
    )
    return JSONResponse(payload, status_code=status_code, headers=response_headers)
