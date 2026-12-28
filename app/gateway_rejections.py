"""Account for requests rejected before the normal settlement path."""
import logging
import re
import time

from . import gateway_db

_FIELDS = {
    "invalid_json": "body", "request_too_large": "body", "unsupported_state": "previous_response_id",
    "model_not_allowed": "model", "invalid_output_limit": "max_output_tokens",
    "file_not_found": "file_id", "not_found": "endpoint",
}


def record(key, body, path, protocol, ip, effort, started, rid, exc):
    if not key or key.get("_log_id"):
        return
    try:
        model = body.get("model")
        if not isinstance(model, str) or not re.fullmatch(r"[\w.:/@+~-]{1,160}", model):
            model = "—"
        reason = str(exc.message)[:240]
        field = _FIELDS.get(exc.code)
        if not field:
            match = re.search(r'\b[a-z][a-z0-9_.]{1,48}\b', reason, re.ASCII)
            field = match[0] if match else ("input" if "工具" in reason else "请求")
        diagnostic = f"{field} · {reason} · 请求 ID {rid}"
        key["_log_id"] = gateway_db.record_usage(
            request_id=rid, captured=key.get("_history"), client=key.get("_client"),
            key_id=key["id"], user_id=key["user_id"], group_id=key["group_id"],
            account_id=None, client_ip=ip, protocol=protocol, endpoint=path,
            model=model, is_stream=body.get("stream") is True, reasoning_effort=effort,
            latency_ms=int(1000*(time.monotonic()-started)), status_code=exc.status_code,
            prompt_tokens=0, completion_tokens=0, error=reason,
            price_snapshot={"rejection": {"field":field,"code":exc.code,"request_id":rid},
                            "route":{"steps":[{"account":"—","reason":diagnostic}]}})
    except Exception:
        logging.getLogger(__name__).exception("Rejected request log failed id=%s", rid)
