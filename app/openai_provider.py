"""OpenAI Platform project-key transport. No subscriber credentials or configurable origin."""
from __future__ import annotations

import asyncio
import json
import math

import httpx

from . import usage as usage_meter

ORIGIN = "https://api.openai.com/v1"
DEFAULT_OUTPUT_TOKENS = 2048
MAX_OUTPUT_TOKENS = 8192
# The shared gateway reservation expires after 20 minutes. Do not keep an
# official generation in flight for longer than half that window.
MAX_REQUEST_SECONDS = 600.0


class OpenAIError(Exception):
    def __init__(self, message, status_code=502, code="upstream_error"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _sync_client(timeout):
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=min(timeout, 10)), trust_env=False,
                        follow_redirects=False, verify=True)


def _async_client(timeout):
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=min(timeout, 10)), trust_env=False,
                             follow_redirects=False, verify=True)


def _headers(credential, stream=False):
    key = credential.get("api_key") if isinstance(credential, dict) else None
    if not isinstance(key, str) or not key.startswith("sk-") or key.startswith("sk-admin-") or not key.isascii() or not all(33 <= ord(c) <= 126 for c in key):
        raise OpenAIError("需要 OpenAI 项目 API Key", 401, "invalid_upstream_credential")
    return {"Authorization": "Bearer " + key, "Accept": "text/event-stream" if stream else "application/json"}


def _status(resp):
    if resp.is_success:
        return
    status = resp.status_code
    if resp.is_redirect:
        raise OpenAIError("OpenAI 官方端点返回重定向，已拒绝跟随", 502)
    # Error bodies can contain sensitive request text or partially echoed credentials.
    code = {401: "upstream_auth", 403: "upstream_permission", 429: "upstream_throttled"}.get(status)
    if status == 429:
        try:
            if resp.json()["error"].get("code") == "insufficient_quota":
                code = "upstream_quota"
        except (ValueError, KeyError, TypeError, AttributeError, httpx.ResponseNotRead):
            pass
    raise OpenAIError(f"OpenAI 官方接口返回 HTTP {status}", status if 400 <= status <= 599 else 502,
                      code or ("upstream_retryable" if status >= 500 else "upstream_request_error"))


def _json_obj(resp):
    try:
        data = resp.json()
    except (ValueError, UnicodeError):
        raise OpenAIError("OpenAI 返回的不是有效 JSON") from None
    if not isinstance(data, dict) or data.get("error"):
        raise OpenAIError("OpenAI 返回了错误或无效对象")
    return data


def list_models(credential):
    try:
        with _sync_client(20.0) as client:
            resp = client.get(ORIGIN + "/models", headers=_headers(credential))
            _status(resp)
            data = _json_obj(resp).get("data")
    except httpx.HTTPError:
        raise OpenAIError("无法连接 OpenAI 模型目录", 502, "upstream_retryable") from None
    if not isinstance(data, list):
        raise OpenAIError("OpenAI 模型目录格式不正确")
    ids = dict.fromkeys(item["id"] for item in data if isinstance(item, dict)
                        and isinstance(item.get("id"), str) and item["id"].strip())
    return [{"id": key, "name": key} for key in ids]


def _unsupported():
    return OpenAIError("此官方接入仅支持无状态文本和函数工具；请使用支持的请求格式", 400, "unsupported_request")


def invalid_requested_limit(protocol, body):
    fields = {"openai": ("max_completion_tokens", "max_tokens"),
              "openai_responses": ("max_output_tokens", "max_tokens")}.get(protocol, ())
    return any(body.get(field) is not None and
               (type(body[field]) is not int or body[field] <= 0) for field in fields)


def output_limit(requested):
    if requested is None:
        return DEFAULT_OUTPUT_TOKENS
    if type(requested) is not int or requested <= 0:
        raise OpenAIError("输出 Token 上限应为正整数", 400, "invalid_output_limit")
    return min(requested, MAX_OUTPUT_TOKENS)


def request_timeout(configured):
    return min(max(configured, 1.0), MAX_REQUEST_SECONDS) if math.isfinite(configured) else MAX_REQUEST_SECONDS


def generation_budget(req):
    """Conservative pre-quote for the supported text/function subset, not tokenization."""
    _, payload = _request(req, req.stream)
    turns = payload.get("messages", payload.get("input"))
    try:
        wire_bytes = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                                    allow_nan=False).encode("utf-8"))
    except (ValueError, TypeError):
        raise _unsupported() from None
    input_quote = wire_bytes + 128 + (16 * len(turns) if isinstance(turns, list) else 16)
    input_quote += 32 * len(payload.get("tools") or [])
    return input_quote, payload.get("max_completion_tokens", payload.get("max_output_tokens"))


def unsupported_options(protocol, body):
    """Inspect raw fields before the cross-provider parser can discard their semantics."""
    common = {"model","stream","temperature","top_p","tools","tool_choice","parallel_tool_calls","store"}
    if body.get("store") is not None and body.get("store") is not False:
        return True
    if protocol == "openai":
        allowed = common | {"messages","max_tokens","max_completion_tokens","stop","reasoning_effort","n","stream_options"}
        so = body.get("stream_options")
        return bool(set(body) - allowed or body.get("n",1) != 1 or
                    (so is not None and (not isinstance(so,dict) or set(so) - {"include_usage"})))
    if protocol == "openai_responses":
        allowed = common | {"input","instructions","max_output_tokens","max_tokens","reasoning","text","previous_response_id"}
        r = body.get("reasoning")
        return bool(set(body) - allowed or body.get("previous_response_id") or
                    (r is not None and (not isinstance(r,dict) or set(r) - {"effort"})))
    return True


def _request(req, stream):
    maximum = output_limit(req.max_tokens)
    if req.protocol == "openai_responses":
        src = req.native_input or {}
        if "input" not in src:
            raise _unsupported()
        data = {k: src[k] for k in ("input","instructions","tools","tool_choice","temperature",
                                     "top_p","parallel_tool_calls","text","reasoning") if k in src}
        if any(not isinstance(t, dict) or t.get("type") != "function" for t in data.get("tools") or []):
            raise _unsupported()
        inp = data["input"]
        if isinstance(inp, list):
            for item in inp:
                if not isinstance(item, dict) or item.get("type", "message") not in ("message","function_call","function_call_output"):
                    raise _unsupported()
                if item.get("type") == "function_call_output" and not isinstance(item.get("output"), str):
                    raise _unsupported()
                if item.get("type") == "function_call" and not isinstance(item.get("arguments"), str):
                    raise _unsupported()
                content = item.get("content")
                if content is not None and not isinstance(content, (str, list)):
                    raise _unsupported()
                for part in content if isinstance(content, list) else []:
                    if (not isinstance(part, dict) or part.get("type") not in ("input_text", "output_text") or
                            not isinstance(part.get("text"), str)):
                        raise _unsupported()
                if "id" in item:  # References to stored items aren't portable between ODAI users/projects.
                    raise _unsupported()
        elif not isinstance(inp, str):
            raise _unsupported()
        data.update(model=req.model, stream=stream, store=False, max_output_tokens=maximum)
        return "/responses", data
    if req.protocol != "openai":
        raise _unsupported()
    data = req.to_openai_body(force_stream=stream)
    for msg in data.get("messages") or []:
        if not isinstance(msg,dict):
            raise _unsupported()
        content = msg.get("content")
        if msg.get("audio") is not None or (content is not None and not isinstance(content, (str, list))):
            raise _unsupported()
        if isinstance(content,list) and any(not isinstance(p,dict) or p.get("type")!="text" or
                                            not isinstance(p.get("text"), str) for p in content):
            raise _unsupported()
    if any(not isinstance(t,dict) or t.get("type")!="function" for t in data.get("tools") or []):
        raise _unsupported()
    data.pop("max_tokens", None)
    data["max_completion_tokens"] = maximum
    data["store"] = False
    return "/chat/completions", data


class UsageCounts(dict):
    """Preserve absent-vs-reported zero without adding billing kwargs."""
    def __init__(self, raw):
        super().__init__(usage_meter.extract(raw))
        raw = raw if isinstance(raw, dict) else {}
        def valid(value):
            return type(value) is int and value >= 0
        self.sources = {
            "prompt_tokens": "reported" if any(valid(raw.get(k)) for k in ("input_tokens", "prompt_tokens")) else "not_reported",
            "completion_tokens": "reported" if any(valid(raw.get(k)) for k in ("output_tokens", "completion_tokens")) else "not_reported",
            "cache_read_tokens": "reported" if any(isinstance(raw.get(k),dict) and valid(raw[k].get("cached_tokens"))
                    for k in ("input_tokens_details", "prompt_tokens_details")) else "not_reported",
        }


def _response_result(data):
    status = data.get("status")
    reason = (data.get("incomplete_details") or {}).get("reason") if isinstance(data.get("incomplete_details"), dict) else None
    limited = status == "incomplete" and reason == "max_output_tokens"
    if status != "completed" and not limited:
        raise OpenAIError("OpenAI 响应未完成", 422 if status == "incomplete" else 502, "incomplete_response")
    if not isinstance(data.get("output"), list):
        raise OpenAIError("OpenAI 响应缺少输出列表")
    parts, calls = [], []
    for item in data["output"]:
        if not isinstance(item, dict):
            raise OpenAIError("OpenAI 响应项格式错误")
        if item.get("type") == "message":
            for part in item.get("content") or []:
                if not isinstance(part, dict):
                    raise OpenAIError("OpenAI 输出文本格式错误")
                if part.get("type") == "refusal":
                    raise OpenAIError("OpenAI 拒绝此请求", 422, "upstream_refusal")
                if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                    parts.append(part["text"])
        elif item.get("type") == "function_call":
            if limited or item.get("status") in ("incomplete", "in_progress"):
                raise OpenAIError("OpenAI 工具参数因输出限制而不完整", 422, "incomplete_response")
            if not all(isinstance(item.get(k), str) for k in ("call_id","name","arguments")):
                raise OpenAIError("OpenAI 函数调用格式错误")
            calls.append({"id": item["call_id"], "type": "function",
                          "function": {"name": item["name"], "arguments": item["arguments"]}})
    finish = "length" if limited else "tool_calls" if calls else "stop"
    return "".join(parts), calls or None, finish, UsageCounts(data.get("usage")), ""


def _chat_result(data):
    choices = data.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise OpenAIError("OpenAI Chat 缺少有效选项")
    choice = choices[0]
    msg = choice.get("message")
    if not isinstance(msg,dict) or choice.get("finish_reason") not in ("stop","tool_calls","length","content_filter"):
        raise OpenAIError("OpenAI Chat 缺少有效终态")
    if msg.get("refusal") or choice["finish_reason"] == "content_filter":
        raise OpenAIError("OpenAI 拒绝此请求", 422, "upstream_refusal")
    if msg.get("content") is not None and not isinstance(msg["content"], str):
        raise OpenAIError("OpenAI Chat 内容格式错误")
    calls = msg.get("tool_calls")
    if calls is not None and (not isinstance(calls,list) or any(not isinstance(c,dict) for c in calls)):
        raise OpenAIError("OpenAI Chat 函数调用格式错误")
    return msg.get("content") or "", calls, choice["finish_reason"], UsageCounts(data.get("usage")), ""


async def complete(req, credential, timeout):
    path, data = _request(req, False)
    try:
        async with _async_client(timeout) as client:
            resp = await asyncio.wait_for(client.post(ORIGIN + path, headers=_headers(credential), json=data),
                                          timeout=request_timeout(timeout))
            _status(resp)
            body = _json_obj(resp)
            return _response_result(body) if path == "/responses" else _chat_result(body)
    except TimeoutError:
        raise OpenAIError("OpenAI 总响应时间超限，上游用量待核对", 504, "official_usage_unavailable") from None
    except httpx.HTTPError:
        raise OpenAIError("OpenAI 官方接口连接失败", 502, "upstream_retryable") from None


def _frame(raw):
    try:
        data = json.loads(raw)
    except ValueError:
        raise OpenAIError("OpenAI 流数据不是有效 JSON") from None
    if not isinstance(data,dict) or data.get("error") or data.get("type") in ("error","response.failed"):
        raise OpenAIError("OpenAI 流返回错误")
    return data


class _Decoder:
    def __init__(self, responses):
        self.responses = responses
        self.emitted_text = []
        self.finish = None
        self.ended = False
        self.reported = {}

    def events(self, raw):
        if raw == "[DONE]":
            if self.responses or self.finish is None:
                raise OpenAIError("OpenAI 流缺少终态", 502, "upstream_interrupted")
            self.ended = True
            return
        frame = _frame(raw)
        if self.responses:
            kind = frame.get("type")
            if kind == "response.output_text.delta":
                delta = frame.get("delta")
                if not isinstance(delta,str):
                    raise OpenAIError("OpenAI 文本增量格式错误")
                if delta:
                    self.emitted_text.append(delta)
                    yield {"type":"delta","text":delta}
            if kind in ("response.completed","response.incomplete"):
                resp = frame.get("response")
                if not isinstance(resp,dict) or resp.get("status") != kind.split(".")[1]:
                    raise OpenAIError("OpenAI 流终态格式错误")
                text,calls,self.finish,usage,_ = _response_result(resp)
                already = "".join(self.emitted_text)
                if already and not text.startswith(already):
                    raise OpenAIError("OpenAI 结束帧与文本增量不一致")
                if len(text) > len(already):
                    yield {"type":"delta","text":text[len(already):]}
                if calls:
                    yield {"type":"tool_calls","calls":[dict(c,index=i) for i,c in enumerate(calls)]}
                self.ended = True
                yield {"type":"usage","usage":usage}
            return
        if isinstance(frame.get("usage"),dict):
            usage_meter.merge(self.reported,frame["usage"])
        choices = frame.get("choices")
        if not isinstance(choices,list):
            raise OpenAIError("OpenAI 流缺少选项")
        if not choices:  # include_usage frame
            return
        if len(choices)!=1 or not isinstance(choices[0],dict) or choices[0].get("index",0)!=0:
            raise OpenAIError("OpenAI Chat 返回多个未请求的选项")
        choice = choices[0]
        if self.finish is not None:
            raise OpenAIError("OpenAI Chat 在终态后返回了额外选项")
        d=choice.get("delta") or {}
        if not isinstance(d,dict):
            raise OpenAIError("OpenAI Chat 增量格式错误")
        if d.get("refusal") or choice.get("finish_reason") == "content_filter":
            raise OpenAIError("OpenAI 拒绝此请求",422,"upstream_refusal")
        if d.get("content"):
            if not isinstance(d["content"],str):
                raise OpenAIError("OpenAI 文本增量格式错误")
            yield {"type":"delta","text":d["content"]}
        if d.get("tool_calls"):
            raw_calls = d["tool_calls"]
            if not isinstance(raw_calls,list) or any(not isinstance(c,dict) for c in raw_calls):
                raise OpenAIError("OpenAI 函数调用增量格式错误")
            yield {"type":"tool_calls","calls":raw_calls}
        if choice.get("finish_reason") is not None:
            self.finish=choice["finish_reason"]
            if self.finish not in ("stop","tool_calls","length"):
                raise OpenAIError("OpenAI Chat 未知终态")

    def finish_events(self):
        if not self.ended:
            raise OpenAIError("OpenAI 流在终态前中断",502,"upstream_interrupted")
        if not self.responses:
            yield {"type":"usage","usage":UsageCounts(self.reported)}
        yield {"type":"finish","reason":self.finish}


async def stream(req, credential, timeout):
    path,data=_request(req,True)
    dec=_Decoder(path=="/responses")
    try:
        async with _async_client(timeout) as client:
            async with client.stream("POST",ORIGIN+path,headers=_headers(credential,True),json=data) as resp:
                if not resp.is_success:
                    if resp.status_code == 429:
                        await resp.aread()
                    _status(resp)
                if "text/event-stream" not in resp.headers.get("content-type","").lower():
                    raise OpenAIError("OpenAI 未返回事件流")
                async for line in resp.aiter_lines():
                    if line.startswith("data:") and line[5:].strip():
                        for event in dec.events(line[5:].strip()):
                            yield event
                        if dec.ended:
                            break
        for event in dec.finish_events():
            yield event
    except httpx.HTTPError:
        raise OpenAIError("OpenAI 流连接失败",502,"upstream_interrupted") from None


def panel_stream(req, credential, timeout=60.0):
    path,data=_request(req,True)
    dec=_Decoder(False)
    try:
        with _sync_client(timeout) as client:
            with client.stream("POST",ORIGIN+path,headers=_headers(credential,True),json=data) as resp:
                _status(resp)
                if "text/event-stream" not in resp.headers.get("content-type","").lower():
                    raise OpenAIError("OpenAI 未返回事件流")
                yield {"type":"connected"}
                for line in resp.iter_lines():
                    if line.startswith("data:") and line[5:].strip():
                        yield from dec.events(line[5:].strip())
                        if dec.ended:
                            break
        for event in dec.finish_events():
            if event["type"]=="usage":
                u=event["usage"]
                event.update(tokens=u["prompt_tokens"]+u["completion_tokens"])
            yield event
    except httpx.HTTPError:
        raise OpenAIError("OpenAI 流连接失败",502,"upstream_interrupted") from None
