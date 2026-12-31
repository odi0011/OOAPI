"""四端协议自动适配转换层：普通端（Plain）、OpenAI、Claude（Anthropic）、Google Gemini。"""

from __future__ import annotations

import base64
from contextvars import ContextVar
import json
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from . import gateway_media as media


@dataclass
class CanonicalRequest:
    protocol: str  # "plain" | "openai" | "openai_responses" | "claude" | "gemini"
    model: str
    messages: list[dict[str, Any]]
    stream: bool = False
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    stop: list[str] | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None
    extra: dict[str, Any] = field(default_factory=dict)
    endpoint: str = ""
    reasoning_effort: str = ""
    native_input: dict = field(default_factory=dict)
    use_native: bool = False
    raw_tools: bool = False
    public_alias: str = ""
    adapt_steps: list[dict] | None = None
    tool_history: list[dict] | None = field(default=None, repr=False)
    seed: int | None = None
    response_format: dict[str, Any] | None = None

    def to_openai_body(self, *, force_stream: bool | None = None) -> dict[str, Any]:
        stream = self.stream if force_stream is None else force_stream
        body: dict[str, Any] = {
            "model": self.model,
            "messages": self.messages,
            "stream": stream,
        }
        if stream:
            body["stream_options"] = {"include_usage": True}
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if self.top_p is not None:
            body["top_p"] = self.top_p
        if self.max_tokens is not None:
            body["max_tokens"] = self.max_tokens
        if self.stop:
            body["stop"] = self.stop
        if self.seed is not None:
            body["seed"] = self.seed
        if self.response_format is not None:
            body["response_format"] = self.response_format
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        if self.tools:
            body["tools"] = self.tools
        if self.tool_choice is not None:
            body["tool_choice"] = self.tool_choice
        body.update(self.extra)
        return body


def new_req_id(prefix: str = "chatcmpl") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:24]}"


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text) // 3)


def validate_tools(messages: list[dict[str, Any]]) -> None:
    pending = set()
    for turn in messages:
        if not isinstance(turn, dict):
            raise ValueError('消息应为对象')
        if turn.get('role') == 'tool':
            key = turn.get('tool_call_id')
            if not isinstance(key, str) or key not in pending:
                raise ValueError('工具结果缺少匹配的 tool_call_id')
            pending.remove(key)
            continue
        if pending:
            raise ValueError('工具调用缺少对应结果')
        if turn.get('tool_calls') and not isinstance(turn['tool_calls'],list):
            raise ValueError('tool_calls 必须为数组')
        for call in turn.get('tool_calls') or []:
            key = call.get('id') if isinstance(call, dict) else None
            if turn.get('role') != 'assistant' or not isinstance(key, str) or not key or key in pending:
                raise ValueError('工具调用 ID 无效或重复')
            pending.add(key)
    if pending:
        raise ValueError('工具调用缺少对应结果')


def _empty_content(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, list):
        return len(value) == 0
    return False


def _merge_reasoning_content(dst: dict[str, Any], src: dict[str, Any]) -> None:
    reasoning = src.get("reasoning_content")
    if not isinstance(reasoning, str) or not reasoning:
        return
    previous = dst.get("reasoning_content")
    if isinstance(previous, str) and previous:
        dst["reasoning_content"] = previous + "\n" + reasoning
    else:
        dst["reasoning_content"] = reasoning


def _merge_adjacent_tool_calls(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    if len(messages) < 2:
        return messages, False
    out: list[dict[str, Any]] = []
    changed = False
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "assistant" and out:
            previous = out[-1]
            if isinstance(previous, dict) and previous.get("role") == "assistant":
                calls = message.get("tool_calls")
                prev_calls = previous.get("tool_calls")
                if (isinstance(calls, list) and calls and _empty_content(message.get("content"))
                        and isinstance(prev_calls, list) and prev_calls):
                    previous["tool_calls"] = [*prev_calls, *calls]
                    _merge_reasoning_content(previous, message)
                    changed = True
                    continue
                if ("tool_calls" not in message and isinstance(message.get("content"), str)
                        and message.get("content") and isinstance(prev_calls, list) and prev_calls
                        and _empty_content(previous.get("content"))):
                    previous["content"] = message["content"]
                    _merge_reasoning_content(previous, message)
                    changed = True
                    continue
        out.append(message)
    return (out, True) if changed else (messages, False)


def _repack_tool_result_blocks(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    if len(messages) < 3:
        return messages, False
    out: list[Any] = []
    changed = False
    index = 0
    while index < len(messages):
        message = messages[index]
        if not (isinstance(message, dict) and message.get("role") == "assistant"
                and isinstance(message.get("tool_calls"), list) and message["tool_calls"]):
            out.append(message)
            index += 1
            continue
        wanted: set[str] = set()
        for call in message["tool_calls"]:
            if isinstance(call, dict) and isinstance(call.get("id"), str) and call["id"]:
                wanted.add(call["id"])
        out.append(message)
        index += 1
        results: list[Any] = []
        between: list[Any] = []
        saw_non_tool = False
        while index < len(messages):
            candidate = messages[index]
            if not isinstance(candidate, dict):
                break
            role = candidate.get("role")
            if role == "tool":
                call_id = candidate.get("tool_call_id")
                if not isinstance(call_id, str) or call_id not in wanted:
                    break
                results.append(candidate)
                if saw_non_tool:
                    changed = True
                index += 1
                continue
            if not results:
                break
            if role == "assistant":
                next_calls = candidate.get("tool_calls")
                if isinstance(next_calls, list) and next_calls:
                    break
            between.append(candidate)
            saw_non_tool = True
            index += 1
        out.extend(results)
        out.extend(between)
    return (out, True) if changed else (messages, False)


def _cleanup_orphan_tool_calls(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    if not messages:
        return messages, False
    call_ids: set[str] = set()
    result_ids: set[str] = set()
    bad_name_ids: set[str] = set()
    has_traffic = False
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if isinstance(call_id, str) and call_id:
                result_ids.add(call_id)
                has_traffic = True
        elif role == "assistant":
            calls = message.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    call_id = call.get("id")
                    if isinstance(call_id, str) and call_id:
                        call_ids.add(call_id)
                        has_traffic = True
                        fn = call.get("function")
                        if isinstance(fn, dict) and isinstance(fn.get("name"), str) and not fn["name"].strip():
                            bad_name_ids.add(call_id)
    if not has_traffic:
        return messages, False
    keep = {call_id for call_id in call_ids if call_id not in bad_name_ids and call_id in result_ids}
    changed = False
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            continue
        kept = [
            call for call in calls
            if isinstance(call, dict) and isinstance(call.get("id"), str) and call.get("id") in keep
        ]
        if len(kept) == len(calls):
            continue
        changed = True
        if kept:
            message["tool_calls"] = kept
        else:
            message.pop("tool_calls", None)
    kept_messages: list[Any] = []
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            if not (isinstance(call_id, str) and call_id in keep):
                changed = True
                continue
        kept_messages.append(message)
    return (kept_messages, True) if changed else (messages, False)


def repair_tool_messages(messages: list[dict[str, Any]], *, preserve_unmatched=False) -> list[dict[str, Any]]:
    """出站前修复工具调用历史配对：合并、重排、剔除无法配对的调用/结果。"""
    if not isinstance(messages, list) or not messages:
        return messages
    messages, _ = _merge_adjacent_tool_calls(messages)
    messages, _ = _repack_tool_result_blocks(messages)
    if not preserve_unmatched:
        messages, _ = _cleanup_orphan_tool_calls(messages)
    return messages


def merge_tool_deltas(calls: dict[int, dict], fragments: list[dict]) -> None:
    for pos, fragment in enumerate(fragments):
        if not isinstance(fragment, dict):
            continue
        index = fragment.get('index', pos)
        if type(index) is not int or index < 0:
            continue
        call = calls.setdefault(index, {'id': f'call_{uuid.uuid4().hex[:24]}', 'type': 'function', 'function': {'name': '', 'arguments': ''}})
        if fragment.get('id'):
            call['id'] = str(fragment['id'])
        fn = fragment.get('function') or {}
        if not isinstance(fn,dict):
            continue
        if fn.get('name') and not call['function']['name']:
            call['function']['name'] = str(fn['name'])
        if fn.get('arguments'):
            call['function']['arguments'] += str(fn['arguments'])


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in ("text", "input_text", "output_text"):
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(content or "")


def _pick_value(source: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in source and source[key] is not None:
            return source[key]
    return None


def _nested(source: Any, *keys: str) -> Any:
    current = source
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _optional_number(name: str, value: Any, *, minimum: float = 0.0,
                     maximum: float | None = None) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为数字")
    number = float(value)
    if not math.isfinite(number) or number < minimum or (maximum is not None and number > maximum):
        raise ValueError(f"{name} 超出有效范围")
    return value


def _optional_positive_int(name: str, value: Any) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} 必须为正整数")
    return value


def _optional_int(name: str, value: Any) -> int | None:
    if value is None:
        return None
    if type(value) is not int:
        raise ValueError(f"{name} 必须为整数")
    return value


def _optional_stop(value: Any, *, name: str = "stop") -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        if any(not isinstance(item, str) for item in value):
            raise ValueError(f"{name} 必须为字符串数组")
        return list(value)
    raise ValueError(f"{name} 必须为字符串或字符串数组")


def _optional_effort(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        if not isinstance(value, str):
            raise ValueError("reasoning_effort 必须为字符串")
        level = value.strip().lower()
        if level:
            return level
    return ""


def _normalize_response_format(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("response_format 必须为对象")
    kind = value.get("type")
    if kind in ("text", "json_object"):
        return {"type": kind}
    if kind == "json_schema":
        inner = value.get("json_schema")
        if isinstance(inner, dict):
            return {"type": "json_schema", "json_schema": dict(inner)}
        name = value.get("name")
        schema = value.get("schema")
        if isinstance(name, str) and name.strip() and isinstance(schema, dict):
            normalized: dict[str, Any] = {"name": name.strip(), "schema": schema}
            if isinstance(value.get("strict"), bool):
                normalized["strict"] = value["strict"]
            if isinstance(value.get("description"), str):
                normalized["description"] = value["description"]
            return {"type": "json_schema", "json_schema": normalized}
        raise ValueError("response_format.json_schema 缺少有效定义")
    raise ValueError("response_format 仅支持 text、json_object 或 json_schema")


def _responses_response_format(body: dict[str, Any]) -> dict[str, Any] | None:
    if body.get("response_format") is not None:
        return _normalize_response_format(body.get("response_format"))
    text = body.get("text")
    if isinstance(text, dict) and text.get("format") is not None:
        return _normalize_response_format(text.get("format"))
    return None


def _gemini_response_format(gen: dict[str, Any]) -> dict[str, Any] | None:
    if gen.get("response_format") is not None:
        return _normalize_response_format(gen.get("response_format"))
    mime = _pick_value(gen, ("responseMimeType", "response_mime_type"))
    schema = _pick_value(gen, ("responseSchema", "response_schema"))
    if mime is not None and not isinstance(mime, str):
        raise ValueError("responseMimeType 必须为字符串")
    if schema is not None and not isinstance(schema, dict):
        raise ValueError("responseSchema 必须为对象")
    json_requested = isinstance(mime, str) and mime.strip().lower().startswith("application/json")
    if isinstance(schema, dict):
        title = schema.get("title")
        name = title.strip() if isinstance(title, str) and title.strip() else "response"
        return {"type": "json_schema", "json_schema": {"name": name, "schema": schema}}
    if json_requested:
        return {"type": "json_object"}
    return None


def _tool_arguments_object(fn: dict[str, Any]) -> dict[str, Any]:
    raw = fn.get("arguments")
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------
# Inbound Parsers（四端请求 -> 统一内部格式）
# ---------------------------------------------------------------------------


def normalize_tool_choice(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        if value not in ('auto', 'none', 'required'):
            raise ValueError('tool_choice 仅支持 auto、none、required 或指定函数')
        return value
    if isinstance(value, dict):
        kind = value.get('type')
        if kind == 'function':
            fn = value.get('function') if isinstance(value.get('function'), dict) else {}
            name = fn.get('name') or value.get('name')
            if not isinstance(name, str) or not name.strip():
                raise ValueError('tool_choice 缺少函数名')
            return {'type': 'function', 'function': {'name': name.strip()}}
        if kind in ('auto', 'none', 'required'):
            return kind
    raise ValueError('tool_choice 仅支持 auto、none、required 或指定函数')


def parse_openai_chat(body: dict[str, Any], *, adapt_media=False) -> CanonicalRequest:
    model = str(body.get("model") or "").strip()
    messages = body.get("messages")
    if not model:
        raise ValueError("缺少 model 字段")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages 必须为非空数组")
    raw_choice = body.get("tool_choice")
    return CanonicalRequest(
        protocol="openai",
        model=model,
        messages=_normalize_chat(messages, adapt_media),
        stream=bool(body.get("stream")),
        temperature=_optional_number("temperature", body.get("temperature")),
        top_p=_optional_number("top_p", body.get("top_p"), maximum=1.0),
        max_tokens=_optional_positive_int(
            "max_tokens", _pick_value(body, ("max_completion_tokens", "max_tokens"))
        ),
        stop=_optional_stop(body.get("stop")),
        seed=_optional_int("seed", body.get("seed")),
        response_format=_normalize_response_format(body.get("response_format")),
        reasoning_effort=_optional_effort(
            body.get("reasoning_effort"), _nested(body, "reasoning", "effort")
        ),
        tools=body.get("tools") if isinstance(body.get("tools"), list) else None,
        tool_choice=normalize_tool_choice(raw_choice) if raw_choice is not None else None,
    )


COMPACT_SYSTEM_PROMPT = (
    "You are a lossless context compaction engine for an AI gateway. "
    "Compress the conversation history into a concise, high-density structured state summary "
    "that preserves all goals, technical decisions, file paths, identifiers, constraints, "
    "error fixes, and pending tasks so a subsequent model turn can continue seamlessly without losing context."
)


def _decode_compaction_item(item: dict[str, Any]) -> str:
    raw = str(item.get("encrypted_content") or "").strip()
    if not raw:
        return ""
    from . import gateway_db
    return f"[Compacted Context]\n{gateway_db.unseal_compaction(raw)}"


def _file_part(data, *, mime="", filename=""):
    """Preserve inline bytes and references, never fetch a client URL here."""
    if not isinstance(data, str) or not data:
        raise media.UnsupportedMedia("附件缺少文件内容")
    mime = str(mime or "").lower()
    if data[:5].lower() == "data:":
        mime = data[:100].split(";", 1)[0][5:].lower()
    if mime in ("", "application/octet-stream") and not data.startswith(("http:", "https:")):
        # Some clients place a raw Base64 screenshot in file_data. Inspect the
        # first 12 bytes only and reuse the same signatures as the Files API.
        prefix = "data:application/octet-stream;base64,"
        offset = len(prefix) if data[:len(prefix)].lower() == prefix else 0
        try:
            detected = media.sniff_header(base64.b64decode(data[offset:offset+16], validate=True))
        except ValueError:
            detected = ""
        if detected:
            mime = detected
            data = f"data:{mime};base64,{data[offset:]}"
    if mime.startswith("video/"):
        return {"type":"video_url", "video_url":{"url": data}}
    if mime.startswith("image/"):
        return {"type":"image_url", "image_url":{"url": data}}
    if data.startswith(("http:", "https:")):
        raise media.UnsupportedMedia("非图像文件请使用内联内容或上传文件")
    return {"type":"file", "file":{"file_data":data, "filename":filename or "attachment"}}


def _typed_media(part):
    """Return a Chat Completions part for an inline file or a supported media reference."""
    kind = part.get("type")
    if kind in ("image", "document", "video", "audio") and isinstance(part.get("source"), dict):
        return _source_attachment(part)
    if kind in ("image_url", "input_image"):
        original = part.get("image_url")
        image = original if isinstance(original, dict) else {"url": original}
        url = image.get("url")
        if not isinstance(url, str) or not url.strip():
            raise media.UnsupportedMedia("缺少图片地址或文件内容")
        if url[:5].lower() == "data:" and not url[:11].lower().startswith("data:image/"):
            raise media.UnsupportedMedia("图片字段只能发送图片")
        if kind == "image_url" and isinstance(original, dict):
            return part
        detail = part.get("detail")
        return {"type": "image_url", "image_url": {**image, **({"detail": detail} if detail else {})}}
    if kind == "input_audio" and isinstance(part.get("input_audio"), dict):
        return part
    if kind in ("audio_url", "audio"):
        if kind == "audio_url" and part.get("audio_url"):
            return part
        raise media.UnsupportedMedia("音频块需要 input_audio 或 audio_url")
    file = part.get("file") if isinstance(part.get("file"), dict) else part
    video = media.kind(part) == "video"
    ref = (file.get("file_data") or file.get("video_url") or file.get("file_url")
           or file.get("url") or file.get("data"))
    if isinstance(ref, dict):
        ref = ref.get("url")
    mime = file.get("media_type") or file.get("mime_type") or file.get("mimeType")
    if video:
        mime = mime or "video/mp4"
    if isinstance(ref, str) and ref and not ref.startswith(("http://","https://","data:")):
        if not mime and str(file.get("filename") or "").lower().endswith(".mp4"):
            mime = "video/mp4"
        if mime and isinstance(mime, str) and mime.startswith(("video/", "audio/", "image/", "application/")):
            ref = f"data:{mime};base64,{ref}"
    if video and isinstance(ref, str) and ref.startswith("data:") and not ref[:11].lower().startswith("data:video/"):
        raise media.UnsupportedMedia("视频字段需要视频内容")
    if kind == "video_url" and isinstance(part.get("video_url"), dict) and ref:
        return part
    return _file_part(ref, mime=mime, filename=file.get("filename"))


def _gemini_attachment(part):
    inline = part.get("inlineData") or part.get("inline_data")
    source = part.get("fileData") or part.get("file_data")
    data = inline if isinstance(inline, dict) else source
    if not isinstance(data, dict):
        raise media.UnsupportedMedia("附件缺少数据")
    mime = data.get("mimeType") or data.get("mime_type") or "image/png"
    if isinstance(inline, dict):
        if not inline.get("data"):
            raise media.UnsupportedMedia("内联附件缺少数据")
        return _file_part(f"data:{mime};base64,{inline['data']}", mime=mime)
    uri = source.get("fileUri") or source.get("file_uri") or source.get("url")
    if not isinstance(uri, str) or not uri.strip():
        raise media.UnsupportedMedia("缺少附件地址")
    return _file_part(uri.strip(), mime=mime)


def _source_attachment(block):
    source = block["source"]
    kind = block.get("type")
    mime = source.get("media_type") or {
        "image":"image/png", "video":"video/mp4",
    }.get(kind, "application/octet-stream")
    if source.get("type") == "text" and isinstance(source.get("data"), str):
        return {"type":"text", "text":source["data"]}
    data = source.get("url")
    if source.get("type") == "base64" and source.get("data"):
        data = f"data:{mime};base64,{source['data']}"
    if kind == "image":
        return _typed_media({"type":"image_url", "image_url":data})
    return _file_part(data, mime=mime, filename=block.get("title"))


class _ToolParts(list):
    """Internal only, until parallel results have been repaired and validated."""


def _tool_content(value, adapt, *, chat=False):
    if not media.has_nested(value):
        return value if chat else _extract_text(value)
    if not adapt:
        raise media.UnsupportedMedia("工具输出中的附件无法直接转发，请启用智能适配")
    parts = _ToolParts()
    for block in value if isinstance(value, list) else [value]:
        if isinstance(block, str):
            parts.append({"type":"text", "text":block})
        elif not isinstance(block, dict):
            raise media.UnsupportedMedia("工具输出中的附件格式无效")
        elif block.get("type") in ("text", "input_text", "output_text"):
            parts.append({"type":"text", "text":str(block.get("text") or "")})
        elif media.kind(block):
            parts.append(_typed_media(block))
        elif any(k in block for k in ("inlineData","inline_data","fileData","file_data")):
            parts.append(_gemini_attachment(block))
        else:
            raise media.UnsupportedMedia("工具输出中存在无法识别的附件")
    return parts


def prepare_tools(req, *, preserve_unmatched=False):
    rich = any(isinstance(m, dict) and isinstance(m.get("content"), _ToolParts) for m in req.messages)
    messages = repair_tool_messages(req.messages, preserve_unmatched=preserve_unmatched or rich)
    try:
        validate_tools(messages)
    except ValueError as exc:
        if rich:
            raise media.UnsupportedMedia("工具附件缺少完整配对的调用记录") from exc
        raise
    req.messages = messages
    if rich:
        req.tool_history = messages
        # Never send a stale unadapted wire payload via the native stream fast path.
        req.native_input = {}
        _render_tool_history(req, frozenset())


# Limit the size of a single generated tool-media follow-up, never user input.
_MAX_ACTIVE_TOOL_IMAGES = 4


def _render_tool_history(req, unavailable):
    # A later assistant turn already consumed older tool outputs. Replaying
    # those screenshots as new user turns changes the conversation each round.
    history = req.tool_history
    latest = next((i for i in range(len(history)-1, -1, -1)
                   if history[i].get("role") == "assistant"), -1)
    active_images = sum(1 for m in history[latest+1:] if isinstance(m.get("content"), _ToolParts)
                        for p in m["content"] if media.kind(p) == "image")
    excess = max(0, active_images - _MAX_ACTIVE_TOOL_IMAGES)
    skip = excess
    out, pending = [], []
    counts = {}
    historical = forwarded = 0
    for index, msg in enumerate(history):
        if msg.get("role") != "tool" and pending:
            out.append({"role":"user", "content":pending})
            pending = []
        if isinstance(msg.get("content"), _ToolParts):
            chunks = []
            omitted = 0
            for part in msg["content"]:
                if part["type"] == "text":
                    chunks.append(part["text"])
                    continue
                kind = media.kind(part)
                counts[kind] = counts.get(kind, 0) + 1
                if index < latest:
                    historical += 1
                    continue
                if kind == "image" and skip:
                    skip -= 1
                    omitted += 1
                    continue
                label = f"[工具附件 {kind} {counts[kind]}]"
                chunks.append(label)
                if kind in unavailable:
                    chunks.append("工具附件不可读，当前模型无法读取该类型，未获得附件内容。")
                else:
                    pending.extend([{"type":"text","text":label}, part])
                    forwarded += 1
            if omitted:
                chunks.append(f"[本批次较早的 {omitted} 张工具图片未附带]")
            msg = {**msg, "content":"".join(chunks) or "[历史工具附件未重复发送]"}
        out.append(msg)
    if pending:
        out.append({"role":"user", "content":pending})
    req.messages = out
    if counts:
        reason = ("工具附件不可读，已将不可用类型作为工具错误反馈给模型 · " + ", ".join(sorted(unavailable))
                  if unavailable else f"工具附件 · 转发 {forwarded} · 历史 {historical} · 超量 {excess}")
        req.adapt_steps.append({"account":"—", "reason":"智能适配 · " + reason,
                                "adapted_fields":["tool_output.media"], "attachment_types":counts,
                                "history_attachments":historical, "forwarded_attachments":forwarded,
                                "excess_attachments":excess})


def recover_tool_media(req):
    """Reduce only tool results. Never drop direct inputs or guess an upstream limit."""
    if not req.tool_history or req.adapt_steps is None:
        return False
    # Original tool media lives in tool results, original user media never does.
    direct = media.required(m for m in req.tool_history if m.get("role") != "tool")
    current = media.required(req.messages)
    optional = current - direct
    if not optional:
        return False
    # Keep screenshots on image-capable routes even if a tool also returned video.
    remove = optional - {"image"} or optional
    previous = media.required(req.tool_history) - current
    _render_tool_history(req, previous | remove)
    return media.required(req.messages) < current


def _normalize_chat(messages, adapt_media):
    result = []
    for msg in messages:
        if not isinstance(msg, dict):
            result.append(msg)
            continue
        value = msg.get("content")
        if msg.get("role") == "tool" and media.has_nested(value):
            result.append({**msg, "content":_tool_content(value, adapt_media, chat=True)})
            continue
        if isinstance(value, dict) and media.kind(value):
            value = [value]
        if isinstance(value, list):
            if msg.get("role") in ("tool", "function", "system", "developer"):
                media.reject_nested(value, "工具输出或系统消息")
            parts = []
            for part in value:
                if isinstance(part, dict) and part.get("type") in ("input_text", "output_text"):
                    part = {"type": "text", "text": str(part.get("text") or "")}
                elif media.kind(part):
                    part = _typed_media(part)
                parts.append(part)
            msg = {**msg, "content": parts}
        result.append(msg)
    return result


def needs_media_relay(messages):
    return bool(media.required(messages) - {"image"})


def _responses_content(value: Any) -> Any:
    """Preserve text plus image parts for Responses input; flatten text-only content."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and media.kind(value):
        value = [value]
    if not isinstance(value, list):
        return _extract_text(value)
    parts: list[dict[str, Any]] = []
    only_text = True
    for part in value:
        if isinstance(part, str):
            parts.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in ("input_text", "output_text", "text"):
            parts.append({"type": "text", "text": str(part.get("text") or "")})
        elif media.kind(part):
            parts.append(_typed_media(part))
            only_text = False
        elif kind == "refusal":
            parts.append({"type": "text", "text": str(part.get("refusal") or "")})
    if only_text:
        return "".join(p["text"] for p in parts)
    return parts or ""


def parse_openai_responses(body: dict[str, Any], *, adapt_media=False) -> CanonicalRequest:
    model = str(body.get("model") or "").strip()
    if not model:
        raise ValueError("缺少 model 字段")
    messages: list[dict[str, Any]] = []
    if body.get("instructions"):
        media.reject_nested(body["instructions"], "系统消息")
        messages.append({"role": "system", "content": str(body["instructions"])})
    inp = body.get("input")
    if isinstance(inp, dict) and media.kind(inp):
        inp = [inp]
    if isinstance(inp, str):
        messages.append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                messages.append({"role": "user", "content": item})
            elif isinstance(item, dict):
                if item.get('type') == 'reasoning':
                    # Provider reasoning metadata is not a user turn.
                    continue
                if item.get('type') == 'function_call':
                    call = {'type': 'function', 'id': item.get('call_id'),
                            'function': {'name': item.get('name'), 'arguments': item.get('arguments') or '{}'}}
                    if messages and messages[-1].get('role') == 'assistant':
                        messages[-1].setdefault('tool_calls', []).append(call)
                    else:
                        messages.append({'role': 'assistant', 'content': '', 'tool_calls': [call]})
                    continue
                if item.get('type') == 'function_call_output':
                    messages.append({'role': 'tool', 'tool_call_id': item.get('call_id'),
                                     'content': _tool_content(item.get('output'), adapt_media)})
                    continue
                if item.get("type") == "compaction":
                    restored = _decode_compaction_item(item)
                    if restored:
                        messages.append({"role": "system", "content": restored})
                    continue
                if item.get("type") in ("input_text", "output_text") or media.kind(item):
                    content = _responses_content([item])
                    if content:
                        messages.append({"role": "user", "content": content})
                    continue
                role = str(item.get("role") or "user")
                if role in ("tool", "function", "system", "developer"):
                    media.reject_nested(item.get("content"), "工具输出或系统消息")
                messages.append({"role": role, "content": _responses_content(item.get("content"))})
    if not messages:
        raise ValueError("input 不能为空")
    return CanonicalRequest(
        protocol="openai_responses",
        model=model,
        messages=messages,
        stream=bool(body.get("stream")),
        temperature=_optional_number("temperature", body.get("temperature")),
        top_p=_optional_number("top_p", body.get("top_p"), maximum=1.0),
        max_tokens=_optional_positive_int(
            "max_output_tokens",
            _pick_value(body, ("max_output_tokens", "max_tokens", "max_completion_tokens")),
        ),
        stop=_optional_stop(_pick_value(body, ("stop", "stop_sequences"))),
        seed=_optional_int("seed", body.get("seed")),
        response_format=_responses_response_format(body),
        reasoning_effort=_optional_effort(
            body.get("reasoning_effort"), _nested(body, "reasoning", "effort")
        ),
        tools=[{'type': 'function', 'function': {k: v for k, v in t.items() if k != 'type'}}
               if 'function' not in t else t
               for t in body.get('tools') or [] if isinstance(t, dict) and t.get('type')=='function'] or None,
        tool_choice=normalize_tool_choice(body.get('tool_choice')),
    )


def parse_openai_responses_compact(body: dict[str, Any]) -> CanonicalRequest:
    base = parse_openai_responses(body)
    if media.required(base.messages):
        raise media.UnsupportedMedia("压缩端点无法处理非文本附件")
    transcript_parts: list[str] = []
    for msg in base.messages:
        role = str(msg.get("role") or "user").upper()
        content = _extract_text(msg.get("content"))
        if content:
            transcript_parts.append(f"[{role}]\n{content}")
    compact_messages = [
        {"role": "system", "content": COMPACT_SYSTEM_PROMPT},
        {"role": "user", "content": "请将以下上下文高保真压缩：\n\n" + "\n\n".join(transcript_parts)},
    ]
    return CanonicalRequest(
        protocol="openai_responses_compact",
        model=base.model,
        messages=compact_messages,
        stream=False,
        temperature=0.2,
        max_tokens=base.max_tokens or 2048,
    )


def parse_claude_messages(body: dict[str, Any], *, adapt_media=False) -> CanonicalRequest:
    model = str(body.get("model") or "").strip()
    if not model:
        raise ValueError("缺少 model 字段")
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise ValueError("messages 必须为非空数组")
    messages: list[dict[str, Any]] = []
    system = body.get("system")
    if system:
        media.reject_nested(system, "系统消息")
        messages.append({"role": "system", "content": _extract_text(system)})

    for msg in raw_messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if isinstance(content, dict) and media.kind(content):
            content = [content]
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            messages.append({"role": role, "content": str(content or "")})
            continue
        text_parts: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        tool_results: list[dict[str, Any]] = []
        for blk in content:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "text":
                text_parts.append({"type": "text", "text": str(blk.get("text") or "")})
            elif btype in ("image","document","video","audio") and isinstance(blk.get("source"), dict):
                text_parts.append(_source_attachment(blk))
            elif media.kind(blk):
                text_parts.append(_typed_media(blk))
            elif btype == "tool_use":
                tool_calls.append(
                    {
                        "id": str(blk.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                        "type": "function",
                        "function": {
                            "name": str(blk.get("name") or ""),
                            "arguments": json.dumps(blk.get("input") or {}, ensure_ascii=False),
                        },
                    }
                )
            elif btype == "tool_result":
                tool_results.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(blk.get("tool_use_id") or ""),
                        "content": _tool_content(blk.get("content"), adapt_media),
                    }
                )
        if tool_results:
            messages.extend(tool_results)
        if text_parts or tool_calls:
            entry: dict[str, Any] = {"role": role}
            if len(text_parts) == 1 and text_parts[0]["type"] == "text":
                entry["content"] = text_parts[0]["text"]
            elif text_parts:
                entry["content"] = text_parts
            else:
                entry["content"] = ""
            if tool_calls:
                entry["tool_calls"] = tool_calls
            messages.append(entry)

    tools: list[dict[str, Any]] | None = None
    if isinstance(body.get("tools"), list) and body["tools"]:
        tools = []
        for t in body["tools"]:
            if isinstance(t, dict) and t.get("name"):
                tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": t["name"],
                            "description": str(t.get("description") or ""),
                            "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
                        },
                    }
                )
    raw_choice = body.get('tool_choice')
    tool_choice: Any = None
    if raw_choice is not None:
        if not isinstance(raw_choice, dict):
            raise ValueError('Claude tool_choice 应为对象')
        kind = raw_choice.get('type')
        if kind == 'auto':
            tool_choice = 'auto'
        elif kind == 'any':
            tool_choice = 'required'
        elif kind == 'none':
            tool_choice = 'none'
        elif kind == 'tool':
            name = str(raw_choice.get('name') or '').strip()
            if not name:
                raise ValueError('Claude tool_choice 缺少函数名')
            tool_choice = {'type': 'function', 'function': {'name': name}}
        else:
            raise ValueError('不支持的 Claude tool_choice 类型')
    stop_raw = body.get("stop_sequences") if body.get("stop_sequences") is not None else body.get("stop")
    return CanonicalRequest(
        protocol="claude",
        model=model,
        messages=messages,
        stream=bool(body.get("stream")),
        temperature=_optional_number("temperature", body.get("temperature")),
        top_p=_optional_number("top_p", body.get("top_p"), maximum=1.0),
        max_tokens=_optional_positive_int("max_tokens", body.get("max_tokens")),
        stop=_optional_stop(stop_raw, name="stop_sequences"),
        seed=_optional_int("seed", body.get("seed")),
        response_format=_normalize_response_format(body.get("response_format")),
        reasoning_effort=_optional_effort(
            body.get("reasoning_effort"),
            _nested(body, "reasoning", "effort"),
            _nested(body, "output_config", "effort"),
        ),
        tools=tools or None,
        tool_choice=tool_choice,
    )


def parse_gemini_generate(model: str, body: dict[str, Any], *, stream: bool = False, adapt_media=False) -> CanonicalRequest:
    clean_model = (model or "").strip()
    if clean_model.startswith("models/"):
        clean_model = clean_model[7:]
    if not clean_model:
        raise ValueError("缺少 Gemini 模型名")
    messages: list[dict[str, Any]] = []
    sys_inst = body.get("systemInstruction") or body.get("system_instruction")
    if isinstance(sys_inst, dict) and isinstance(sys_inst.get("parts"), list):
        media.reject_nested(sys_inst["parts"], "系统消息")
        sys_txt = "".join(str(p.get("text") or "") for p in sys_inst["parts"] if isinstance(p, dict))
        if sys_txt:
            messages.append({"role": "system", "content": sys_txt})

    contents = body.get("contents")
    if not isinstance(contents, list) or not contents:
        raise ValueError("contents 必须为非空数组")
    pending = []
    for item in contents:
        if not isinstance(item, dict):
            continue
        role = "assistant" if item.get("role") == "model" else "user"
        parts = item.get("parts") if isinstance(item.get("parts"), list) else []
        out_parts: list[dict[str, Any]] = []
        calls = []
        for p in parts:
            if not isinstance(p, dict):
                continue
            function_call = p.get("functionCall") if isinstance(p.get("functionCall"), dict) else (
                p.get("function_call") if isinstance(p.get("function_call"), dict) else None)
            function_response = p.get("functionResponse") if isinstance(p.get("functionResponse"), dict) else (
                p.get("function_response") if isinstance(p.get("function_response"), dict) else None)
            inline = p.get("inlineData") if isinstance(p.get("inlineData"), dict) else (
                p.get("inline_data") if isinstance(p.get("inline_data"), dict) else None)
            file_data = p.get("fileData") if isinstance(p.get("fileData"), dict) else (
                p.get("file_data") if isinstance(p.get("file_data"), dict) else None)
            if function_call is not None:
                call = function_call
                cid = call.get('id') or 'call_'+uuid.uuid4().hex
                name = call.get('name')
                pending.append((cid,name))
                calls.append({'id':cid,'type':'function','function':{'name':name,'arguments':json.dumps(call.get('args') or {})}})
            elif function_response is not None:
                result = function_response
                content = json.dumps(result.get("response") or {}, ensure_ascii=False)
                if result.get("parts"):
                    parts = result["parts"]
                    if not isinstance(parts, list) or not media.has_nested(parts):
                        raise media.UnsupportedMedia("工具结果中的多媒体附件格式无效")
                    content = _tool_content([content, *parts], adapt_media)
                match = next(((cid,name) for cid,name in pending
                              if (cid==result['id'] if result.get('id') else name==result.get('name'))),None)
                if match is None:
                    raise ValueError('Gemini 工具结果缺少对应调用')
                pending.remove(match)
                messages.append({'role':'tool','tool_call_id':match[0],'content':content})
            elif "text" in p and p.get("text") is not None:
                out_parts.append({"type": "text", "text": str(p["text"])})
            elif inline is not None or file_data is not None:
                out_parts.append(_gemini_attachment(p))
        if calls:
            messages.append({'role':role,'content':out_parts or '', 'tool_calls':calls})
        elif len(out_parts) == 1 and out_parts[0]["type"] == "text":
            messages.append({"role": role, "content": out_parts[0]["text"]})
        elif out_parts:
            messages.append({"role": role, "content": out_parts})

    gen = body.get("generationConfig") if isinstance(body.get("generationConfig"), dict) else {}
    if not gen and isinstance(body.get("generation_config"), dict):
        gen = body["generation_config"]
    tools: list[dict[str, Any]] | None = None
    if isinstance(body.get("tools"), list):
        decls = []
        for t in body["tools"]:
            if not isinstance(t, dict):
                continue
            declarations = t.get("functionDeclarations")
            if not isinstance(declarations, list):
                declarations = t.get("function_declarations")
            if not isinstance(declarations, list):
                continue
            for fd in declarations:
                if isinstance(fd, dict) and fd.get("name"):
                    parameters = (fd.get("parameters") or fd.get("parametersJsonSchema")
                                  or fd.get("parameters_json_schema")
                                  or {"type": "object", "properties": {}})
                    decls.append(
                        {
                            "type": "function",
                            "function": {
                                "name": fd["name"],
                                "description": str(fd.get("description") or ""),
                                "parameters": parameters,
                            },
                        }
                    )
        tools = decls or None
    tool_choice: Any = None
    tool_config = body.get("toolConfig") if isinstance(body.get("toolConfig"), dict) else body.get("tool_config")
    if isinstance(tool_config, dict):
        calling = tool_config.get("functionCallingConfig")
        if not isinstance(calling, dict):
            calling = tool_config.get("function_calling_config")
        if isinstance(calling, dict):
            mode = calling.get("mode")
            if isinstance(mode, str):
                normalized_mode = mode.strip().upper()
                if normalized_mode == "NONE":
                    tool_choice = "none"
                elif normalized_mode == "AUTO":
                    tool_choice = "auto"
                elif normalized_mode == "ANY":
                    allowed = calling.get("allowedFunctionNames")
                    if not isinstance(allowed, list):
                        allowed = calling.get("allowed_function_names")
                    names = [str(name).strip() for name in allowed or []
                             if isinstance(name, str) and name.strip()]
                    if len(names) == 1:
                        tool_choice = {"type": "function", "function": {"name": names[0]}}
                    else:
                        tool_choice = "required"
    if tool_choice is None and body.get("tool_choice") is not None:
        raw_choice = body.get("tool_choice")
        if isinstance(raw_choice, str) and raw_choice.strip().upper() in ("AUTO", "ANY", "NONE"):
            upper_choice = raw_choice.strip().upper()
            tool_choice = {"AUTO": "auto", "ANY": "required", "NONE": "none"}[upper_choice]
        else:
            tool_choice = normalize_tool_choice(raw_choice)
    stop_raw = _pick_value(gen, ("stopSequences", "stop_sequences"))
    if stop_raw is None:
        stop_raw = _pick_value(body, ("stop", "stop_sequences"))
    return CanonicalRequest(
        protocol="gemini",
        model=clean_model,
        messages=messages,
        stream=stream,
        temperature=_optional_number("temperature", gen.get("temperature")),
        top_p=_optional_number("topP", _pick_value(gen, ("topP", "top_p")), maximum=1.0),
        max_tokens=_optional_positive_int(
            "maxOutputTokens", _pick_value(gen, ("maxOutputTokens", "max_output_tokens"))
        ),
        stop=_optional_stop(stop_raw, name="stopSequences"),
        seed=_optional_int("seed", _pick_value(gen, ("seed",)) if gen.get("seed") is not None
                           else body.get("seed")),
        response_format=_gemini_response_format(gen),
        reasoning_effort=_optional_effort(
            body.get("reasoning_effort"),
            _nested(body, "reasoning", "effort"),
            _nested(gen, "thinkingConfig", "thinkingLevel"),
            _nested(gen, "thinking_config", "thinking_level"),
        ),
        tools=tools,
        tool_choice=tool_choice,
    )


def parse_plain_chat(body: dict[str, Any], *, adapt_media=False) -> CanonicalRequest:
    model = str(body.get("model") or "").strip()
    if not model:
        raise ValueError("缺少 model 字段")
    messages: list[dict[str, Any]] = []
    if body.get("system"):
        media.reject_nested(body["system"], "系统消息")
        messages.append({"role": "system", "content": str(body["system"])})
    if isinstance(body.get("messages"), list) and body["messages"]:
        messages.extend(body["messages"])
    elif body.get("prompt") or body.get("message") or body.get("input"):
        value = body.get("prompt") or body.get("message") or body.get("input")
        if isinstance(value, list) and value and all(isinstance(m, dict) and "role" in m for m in value):
            messages.extend(value)
        else:
            messages.append({"role": "user", "content": value if isinstance(value, (list, dict)) else str(value)})
    if not messages:
        raise ValueError("请提供 prompt 或 messages")
    return CanonicalRequest(
        protocol="plain",
        model=model,
        messages=_normalize_chat(messages, adapt_media),
        stream=bool(body.get("stream")),
        temperature=body.get("temperature"),
        top_p=body.get("top_p"),
        max_tokens=body.get("max_tokens"),
    )


# ---------------------------------------------------------------------------
# Outbound Non-Streaming Formatters（统一内部结果 -> 四端原生响应）
# ---------------------------------------------------------------------------


def format_openai_chat(
    req_id: str,
    model: str,
    text: str,
    usage: dict[str, int],
    *,
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str = "stop",
    reasoning_content: str = "",
) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": text}
    if reasoning_content:
        msg["reasoning_content"] = reasoning_content
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {
        "id": req_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}],
        "usage": {
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "prompt_tokens_details": {"cached_tokens": usage.get("cache_read_tokens",0)},
            "completion_tokens": usage.get("completion_tokens", 0),
            "total_tokens": usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0),
        },
    }


def format_openai_responses(req_id: str, model: str, text: str, usage: dict[str, int], *, tool_calls=None, finish_reason="stop",
                            reasoning_content: str = "") -> dict[str, Any]:
    output: list[dict[str, Any]] = []
    if reasoning_content:
        output.append({
            "type": "reasoning",
            "id": f"rs_{uuid.uuid4().hex[:16]}",
            "summary": [{"type": "summary_text", "text": reasoning_content}],
        })
    if text:
        output.append({
            "type": "message",
            "id": f"msg_{uuid.uuid4().hex[:16]}",
            "status": "incomplete" if finish_reason=="length" else "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        })
    output.extend(response_call(call) for call in tool_calls or [])
    return {
        "id": req_id.replace("chatcmpl", "resp"),
        "object": "response",
        "incomplete_details": {"reason":"max_output_tokens"} if finish_reason=="length" else None,
        "created_at": int(time.time()),
        "status": "incomplete" if finish_reason=="length" else "completed",
        "model": model,
        "output": output,
        "output_text": text,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "input_tokens_details": {"cached_tokens": usage.get("cache_read_tokens",0)},
            "output_tokens": usage.get("completion_tokens", 0),
            "total_tokens": usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0),
        },
    }


def format_openai_responses_compact(req_id: str, model: str, text: str, usage: dict[str, int]) -> dict[str, Any]:
    from . import gateway_db
    encoded = gateway_db.seal_compaction(text)
    return {
        "id": req_id.replace("chatcmpl", "resp_cmp"),
        "object": "response.compaction",
        "created_at": int(time.time()),
        "model": model,
        "output": [
            {
                "type": "compaction",
                "id": f"cmp_{uuid.uuid4().hex[:16]}",
                "encrypted_content": encoded,
            },
            {
                "type": "message",
                "id": f"msg_{uuid.uuid4().hex[:16]}",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            },
        ],
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "input_tokens_details": {"cached_tokens": usage.get("cache_read_tokens",0)},
            "output_tokens": usage.get("completion_tokens", 0),
            "total_tokens": usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0),
        },
    }


def _claude_stop_reason(finish_reason: str) -> str:
    mapping = {"length": "max_tokens", "tool_calls": "tool_use", "stop": "end_turn"}
    return mapping.get(finish_reason, "end_turn")


def _claude_usage(usage):
    return {
        "input_tokens": max(0,usage.get("prompt_tokens",0)-usage.get("cache_read_tokens",0)-usage.get("cache_write_tokens",0)),
        "output_tokens": usage.get("completion_tokens", 0),
        "cache_read_input_tokens": usage.get("cache_read_tokens", 0),
        "cache_creation_input_tokens": usage.get("cache_write_tokens", 0),
    }


def format_claude_message(
    req_id: str,
    model: str,
    text: str,
    usage: dict[str, int],
    *,
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str = "stop",
    reasoning_content: str = "",
) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = []
    if reasoning_content:
        blocks.append({"type": "thinking", "thinking": reasoning_content})
    if text:
        blocks.append({"type": "text", "text": text})
    for tc in tool_calls or []:
        fn = tc.get("function") or {}
        blocks.append({"type": "tool_use", "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:12]}", "name": fn.get("name", ""), "input": _tool_arguments_object(fn)})
    if not blocks:
        blocks.append({"type": "text", "text": ""})
    return {
        "id": req_id.replace("chatcmpl", "msg"),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": "tool_use" if tool_calls else _claude_stop_reason(finish_reason),
        "stop_sequence": None,
        "usage": _claude_usage(usage),
    }


def format_gemini_response(model: str, text: str, usage: dict[str, int], *, finish_reason: str = "stop",
                           tool_calls=None, reasoning_content: str = "") -> dict[str, Any]:
    parts = ([{'text': reasoning_content, 'thought': True}] if reasoning_content else []) + ([{'text':text}] if text else [])
    for call in tool_calls or []:
        fn = call.get('function') or {}
        parts.append({'functionCall': {'id': call.get('id'), 'name': fn.get('name', ''),
                                       'args': _tool_arguments_object(fn)}})
    reason = "MAX_TOKENS" if finish_reason == "length" else "STOP"
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": parts},
                "finishReason": reason,
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": usage.get("prompt_tokens", 0),
            "cachedContentTokenCount": usage.get("cache_read_tokens",0),
            "candidatesTokenCount": usage.get("completion_tokens", 0),
            "totalTokenCount": usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0),
        },
        "modelVersion": model,
    }


def format_plain_response(req_id: str, model: str, text: str, usage: dict[str, int], cost_od: float,
                          reasoning_content: str = "") -> dict[str, Any]:
    body = {
        "id": req_id,
        "model": model,
        "content": text,
        "usage": {
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "prompt_tokens_details": {"cached_tokens": usage.get("cache_read_tokens",0)},
            "completion_tokens": usage.get("completion_tokens", 0),
            "total_tokens": usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0),
        },
        "cost_od": cost_od,
        "currency": "OD币",
    }
    if reasoning_content:
        body["reasoning_content"] = reasoning_content
    return body


def format_protocol_error(protocol: str, message: str, *, status_code: int = 400, code: str = "gateway_error") -> dict[str, Any]:
    if protocol == "claude":
        return {"type": "error", "error": {"type": code, "message": message}}
    if protocol == "gemini":
        return {"error": {"code": status_code, "message": message, "status": code.upper()}}
    return {"error": {"message": message, "type": code, "code": code}}


# ---------------------------------------------------------------------------
# Streaming SSE Encoders（统一增量 -> 四端原生 SSE 事件流）
# ---------------------------------------------------------------------------


def sse_data(payload: Any) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def sse_event(event: str, payload: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@dataclass
class _ResponseStream:
    req_id: str
    model: str
    created: int = field(default_factory=lambda: int(time.time()))
    sequence: int = 0
    text_open: bool = False
    reasoning_open: bool = False
    next_index: int = 0
    text_index: int = 0
    reasoning_index: int = 0
    reasoning_text: str = ""

    @property
    def msg_id(self):
        return 'msg_' + self.req_id

    @property
    def reasoning_id(self):
        return 'rs_' + self.req_id

    def event(self, kind, **fields):
        name = 'response.' + kind
        seq = self.sequence
        self.sequence += 1
        return sse_event(name, dict(type=name, sequence_number=seq, **fields))

    def snapshot(self, status):
        return dict(id=self.req_id.replace('chatcmpl','resp'), object='response',
                    created_at=self.created, model=self.model, status=status, output=[],
                    usage=None, error=None, incomplete_details=None)

    def reasoning_delta(self, text):
        events = []
        if not self.reasoning_open:
            self.reasoning_open = True
            self.reasoning_index = self.next_index
            self.next_index += 1
            item = dict(id=self.reasoning_id, type='reasoning', summary=[])
            events.append(self.event('output_item.added', output_index=self.reasoning_index, item=item))
            events.append(self.event('reasoning_summary_part.added', item_id=self.reasoning_id,
                                     output_index=self.reasoning_index, summary_index=0,
                                     part=dict(type='summary_text', text='')))
        self.reasoning_text += text
        events.append(self.event('reasoning_summary_text.delta', item_id=self.reasoning_id,
                                 output_index=self.reasoning_index, summary_index=0, delta=text))
        return ''.join(events)

    def close_reasoning(self):
        if not self.reasoning_open:
            return ''
        self.reasoning_open = False
        item = dict(id=self.reasoning_id, type='reasoning',
                    summary=[dict(type='summary_text', text=self.reasoning_text)])
        return ''.join([
            self.event('reasoning_summary_text.done', item_id=self.reasoning_id,
                       output_index=self.reasoning_index, summary_index=0, text=self.reasoning_text),
            self.event('reasoning_summary_part.done', item_id=self.reasoning_id,
                       output_index=self.reasoning_index, summary_index=0,
                       part=dict(type='summary_text', text=self.reasoning_text)),
            self.event('output_item.done', output_index=self.reasoning_index, item=item),
        ])

    def text_delta(self, text):
        events = []
        if self.reasoning_open:
            events.append(self.close_reasoning())
        if not self.text_open:
            self.text_open = True
            self.text_index = self.next_index
            self.next_index += 1
            msg = dict(type='message', id=self.msg_id, status='in_progress', role='assistant', content=[])
            events.append(self.event('output_item.added', output_index=self.text_index, item=msg))
            events.append(self.event('content_part.added', item_id=self.msg_id,
                                     output_index=self.text_index, content_index=0,
                                     part=dict(type='output_text', text='', annotations=[])))
        pos = dict(item_id=self.msg_id, output_index=self.text_index, content_index=0)
        events.append(self.event('output_text.delta', **pos, delta=text, logprobs=[]))
        return ''.join(events)


@dataclass
class _ClaudeStream:
    req_id: str
    text_open: bool = False
    thinking_open: bool = False
    thinking_index: int = 0
    text_index: int = 0
    next_index: int = 0


_claude_state: ContextVar[_ClaudeStream | None] = ContextVar("claude_stream_state", default=None)


def _claude(req_id: str, model: str) -> _ClaudeStream:
    state = _claude_state.get()
    if state is None or state.req_id != req_id:
        state = _ClaudeStream(req_id)
        _claude_state.set(state)
    return state


# One ASGI task per response. No shared request map or retained text buffers.
_response_state: ContextVar[_ResponseStream | None] = ContextVar('response_state', default=None)


def _response(req_id, model):
    state = _response_state.get()
    if state is None or state.req_id != req_id:
        state = _ResponseStream(req_id, model)
        _response_state.set(state)
    return state


def response_failure(req_id, model, message, *, code="server_error"):
    state = _response(req_id, model)
    failed = state.snapshot('failed')
    failed['error'] = dict(code=code, message=message)
    return state.event('failed', response=failed)


def stream_start_chunks(protocol: str, req_id: str, model: str, prompt_tokens: int = 0) -> list[str]:
    if protocol == "claude":
        _claude(req_id, model)
        msg_id = req_id.replace("chatcmpl", "msg")
        return [
            sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": prompt_tokens, "output_tokens": 0},
                    },
                },
            ),
        ]
    if protocol == "openai_responses":
        state = _ResponseStream(req_id, model)
        _response_state.set(state)
        return [state.event(kind, response=state.snapshot('in_progress'))
                for kind in ('created','in_progress')]
    if protocol == "openai":
        return [sse_data(dict(id=req_id, object='chat.completion.chunk', created=int(time.time()),
                              model=model, choices=[dict(index=0, delta=dict(role='assistant', content=''),
                                                         finish_reason=None)]))]
    return []


def _claude_close_thinking(state: _ClaudeStream) -> str:
    if not state.thinking_open:
        return ""
    state.thinking_open = False
    return sse_event('content_block_stop', {'type': 'content_block_stop', 'index': state.thinking_index})


def stream_delta_chunk(protocol: str, req_id: str, model: str, delta_text: str) -> str:
    if protocol == "claude":
        state = _claude(req_id, model)
        prefix = _claude_close_thinking(state)
        if not state.text_open:
            state.text_index = state.next_index
            state.next_index += 1
            state.text_open = True
            prefix += sse_event(
                "content_block_start",
                {"type": "content_block_start", "index": state.text_index,
                 "content_block": {"type": "text", "text": ""}},
            )
        return prefix + sse_event(
            "content_block_delta",
            {"type": "content_block_delta", "index": state.text_index,
             "delta": {"type": "text_delta", "text": delta_text}},
        )
    if protocol == "gemini":
        return sse_data({"candidates": [{"content": {"role": "model", "parts": [{"text": delta_text}]}, "index": 0}], "modelVersion": model})
    if protocol == "openai_responses":
        return _response(req_id, model).text_delta(delta_text)
    if protocol == "plain":
        return sse_data({"delta": delta_text})
    return sse_data(
        {
            "id": req_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": {"content": delta_text}, "finish_reason": None}],
        }
    )


def stream_reasoning_chunk(req_id: str, model: str, text: str, protocol: str = "openai") -> str:
    if protocol == "claude":
        state = _claude(req_id, model)
        prefix = ""
        if not state.thinking_open:
            state.thinking_index = state.next_index
            state.next_index += 1
            state.thinking_open = True
            prefix = sse_event(
                "content_block_start",
                {"type": "content_block_start", "index": state.thinking_index,
                 "content_block": {"type": "thinking", "thinking": ""}},
            )
        return prefix + sse_event(
            "content_block_delta",
            {"type": "content_block_delta", "index": state.thinking_index,
             "delta": {"type": "thinking_delta", "thinking": text}},
        )
    if protocol == "gemini":
        return sse_data({
            "candidates": [{"content": {"role": "model", "parts": [{"text": text, "thought": True}]}, "index": 0}],
            "modelVersion": model,
        })
    if protocol == "plain":
        return sse_data({"reasoning_delta": text})
    if protocol == "openai_responses":
        return _response(req_id, model).reasoning_delta(text)
    return sse_data(
        {
            "id": req_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": {"reasoning_content": text}, "finish_reason": None}],
        }
    )


def response_call(call: dict) -> dict:
    return {'type': 'function_call', 'id': 'fc_' + call['id'], 'call_id': call['id'], 'status': 'completed', **call['function']}


def stream_end_chunks(protocol: str, req_id: str, model: str, full_text: str, usage: dict[str, int], cost_od: float,
                      *, tool_calls: list[dict] | None = None, finish_reason="stop",
                      reasoning_content: str = "") -> list[str]:
    if protocol == "claude":
        stream_state = _claude(req_id, model)
        blocks: list[str] = []
        if stream_state.thinking_open:
            blocks.append(_claude_close_thinking(stream_state))
        if stream_state.text_open:
            blocks.append(sse_event('content_block_stop', {'type': 'content_block_stop', 'index': stream_state.text_index}))
            stream_state.text_open = False
        for i, call in enumerate(tool_calls or [], start=stream_state.next_index):
            fn = call['function']
            blocks += [sse_event('content_block_start', {'type': 'content_block_start', 'index': i,
                       'content_block': {'type': 'tool_use', 'id': call['id'], 'name': fn['name'], 'input': {}}}),
                       sse_event('content_block_delta', {'type': 'content_block_delta', 'index': i,
                       'delta': {'type': 'input_json_delta', 'partial_json': fn['arguments']}}),
                       sse_event('content_block_stop', {'type': 'content_block_stop', 'index': i})]
        if not blocks:
            blocks += [
                sse_event('content_block_start', {'type': 'content_block_start', 'index': 0,
                           'content_block': {'type': 'text', 'text': ''}}),
                sse_event('content_block_stop', {'type': 'content_block_stop', 'index': 0}),
            ]
        return blocks + [
            sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use" if tool_calls else _claude_stop_reason(finish_reason), "stop_sequence": None},
                    "usage": _claude_usage(usage),
                },
            ),
            sse_event("message_stop", {"type": "message_stop"}),
        ]
    if protocol == "gemini":
        return [sse_data(format_gemini_response(model,'',usage,finish_reason=finish_reason,tool_calls=tool_calls))]
    if protocol == "openai_responses":
        state = _response(req_id, model)
        result = format_openai_responses(req_id, model, full_text, usage, tool_calls=tool_calls,
                                         finish_reason=finish_reason, reasoning_content=reasoning_content)
        result.update(created_at=state.created, error=None)
        events = []
        if reasoning_content:
            if not state.reasoning_text and not state.reasoning_open:
                events.append(state.reasoning_delta(reasoning_content))
            elif state.reasoning_text != reasoning_content:
                state.reasoning_text = reasoning_content
            if state.reasoning_open:
                events.append(state.close_reasoning())
        for item in result['output']:
            if item['type'] == 'reasoning':
                item['id'] = state.reasoning_id
            elif item['type'] == 'message':
                item['id'] = state.msg_id
        if full_text:
            msg = next(item for item in result['output'] if item['type'] == 'message')
            if not state.text_open:
                events.append(state.text_delta(full_text))
            pos = dict(item_id=state.msg_id, output_index=state.text_index, content_index=0)
            events += [state.event('output_text.done', **pos, text=full_text, logprobs=[]),
                       state.event('content_part.done', **pos, part=msg['content'][0]),
                       state.event('output_item.done', output_index=state.text_index, item=msg)]
        for i, item in enumerate(result['output']):
            if item['type'] != 'function_call':
                continue
            pos = dict(item_id=item['id'], output_index=i)
            events += [state.event('output_item.added', output_index=i,
                                   item={**item, 'status':'in_progress', 'arguments':''}),
                       state.event('function_call_arguments.delta', **pos, delta=item['arguments']),
                       state.event('function_call_arguments.done', **pos, name=item['name'], arguments=item['arguments']),
                       state.event('output_item.done', output_index=i, item=item)]
        return events + [state.event(result['status'], response=result)]
    if protocol == "plain":
        return [sse_data({"done": True, "usage": usage, "cost_od": cost_od, "currency": "OD币"})]
    return [
        sse_data(
            {
                "id": req_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if tool_calls else finish_reason}],
                "usage": {
                    "prompt_tokens": usage.get("prompt_tokens", 0),
                    "prompt_tokens_details": {"cached_tokens": usage.get("cache_read_tokens",0)},
                    "completion_tokens": usage.get("completion_tokens", 0),
                    "total_tokens": usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0),
                },
            }
        ),
        "data: [DONE]\n\n",
    ]
