"""Short-lived Responses history. Never persist prompts or reuse another key's state."""
import json
import threading
import time
from collections import OrderedDict

from .gateway_router import GatewayError

_MAX_BYTES = 32 * 1024 * 1024
_MAX_ENTRY = 4 * 1024 * 1024
_cache = OrderedDict()
_lock = threading.Lock()
_used = 0


def _trim(now):
    global _used
    while _cache and (_used > _MAX_BYTES or len(_cache) > 512 or next(iter(_cache.values()))[0] <= now):
        _used -= len(_cache.popitem(last=False)[1][1])


def _scope(key, model, rid):
    return key["user_id"], key["id"], key["group_id"], model, rid


def _items(value):
    if isinstance(value, str):
        return [{"role":"user", "content":value}]
    if not isinstance(value, list):
        raise ValueError("input 必须为文本或数组")
    return value


def normalize_tools(items):
    """Only collapse identical replays. Never guess which outstanding tool a result belongs to."""
    seen = {}
    result = []
    for item in items:
        if isinstance(item, dict) and item.get("type") in ("function_call","function_call_output"):
            kind = item["type"]
            cid = item.get("call_id")
            if not isinstance(cid,str) or not cid.strip():
                raise ValueError(f"input.{kind}.call_id 缺失或无效")
            identity = (kind,cid)
            payload = (item.get("name"),item.get("arguments")) if kind=="function_call" else item.get("output")
            if identity in seen:
                if seen[identity] != payload:
                    raise ValueError(f"input.{kind}.call_id 重复且内容冲突")
                continue
            seen[identity] = payload
        result.append(item)
    # Parallel calls may complete out of order. Reorder within a contiguous
    # result block only, never across a message or another tool invocation.
    order = {cid:i for i,(kind,cid) in enumerate(seen) if kind=="function_call"}
    start = 0
    while start < len(result):
        end = start
        while end < len(result) and isinstance(result[end],dict) and result[end].get("type")=="function_call_output":
            end += 1
        if end-start > 1:
            result[start:end] = sorted(result[start:end],key=lambda x:order.get(x["call_id"],len(seen)))
        start = max(start+1,end)
    return result


def prepare(key, body):
    if key.get("smart_adapt") is not True:
        return body
    previous = body.get("previous_response_id")
    model = str(body.get("model") or "").strip()
    items = _items(body.get("input"))
    if previous:
        with _lock:
            _trim(time.monotonic())
            entry = _cache.get(_scope(key, model, previous)) if isinstance(previous,str) else None
        if not entry:
            raise GatewayError("previous_response_id 不可用或已过期，请提供完整历史",
                               status_code=400, code="unsupported_state")
        history = json.loads(entry[1])
        if items[:len(history)] != history:
            items = history + items
    items = normalize_tools(items)
    if body.get("store", True) is True:
        key["_response_input"] = (model,items)
    result = dict(body)
    result.pop("previous_response_id",None)
    if previous or isinstance(body.get("input"),list):
        result["input"] = items
    return result


def remember(key, req_id, text, calls):
    global _used
    if "_response_input" not in key:
        return
    model, items = key["_response_input"]
    output = [{"role":"assistant","content":text}] if text else []
    for call in calls or ():
        fn = call.get("function") or {}
        output.append(dict(type="function_call", call_id=call.get("id"),
                           name=fn.get("name"), arguments=fn.get("arguments")))
    if not output:
        return
    try:
        data = json.dumps(items+output, separators=(",",":"), ensure_ascii=False).encode()
    except (ValueError, TypeError, RecursionError):
        # Never turn an already settled response into an error on cache failure.
        return
    if len(data) > _MAX_ENTRY:
        return
    identity = _scope(key, model, req_id.replace("chatcmpl","resp"))
    with _lock:
        now = time.monotonic()
        if identity in _cache:
            return
        _cache[identity] = (now+1200,data)
        _used += len(data)
        _trim(now)
