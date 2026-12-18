"""WorkBuddy/CodeBuddy 出站兼容处理。

对齐官方桌面端请求形态，并处理上游渠道校验（code 11128）与工具历史配对（11148）：
- 出站指纹脱敏（system/messages/tool_calls/reasoning/tools descriptions）；
- 官方请求头与请求体补齐（版本、会话头族、stream_options、cache_retention、extra_vars 等）；
- 工具调用配对自愈（合并相邻、重排插入消息、剔除孤儿调用/结果）；
- 11128 三阶内容救援与 30 分钟记忆。
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
import uuid
from typing import Any

from .gateway_protocols import repair_tool_messages

WB_VERSION_CN = "5.13.1"
WB_CLI_VERSION_CN = "2.185.0"
WB_VERSION_GLOBAL = "5.12.5"
WB_CLI_VERSION_GLOBAL = "2.181.0"
WB_SDK_VERSION = "7.39.0"
WB_NODE_VERSION = "v22.21.1"

NEUTRAL_SYSTEM = (
    "You are a helpful assistant. Respond in the user's language, "
    "follow the user's instructions, and be direct and concise."
)

DEFAULT_SYSTEM = "You are a helpful assistant."

# ---------------------------------------------------------------------------
# 指纹脱敏
# ---------------------------------------------------------------------------

_ANTHROPIC_HDR_RE = re.compile(r"(?i)x-anthropic-billing-header:[^;\"'\n]*;?\s*")
_BARE_HDR_RE = re.compile(r"(?i)x-anthropic-billing-header")
_CC_KV_RE = re.compile(r"(?i)\bcc_[a-z0-9_]+=[^;\"'\n]*;?\s*")
_CODEX_INTRO_RE = re.compile(r"(?i)You are a coding agent running in the Codex CLI(?: tool)?[^.\n]*\.")
_IDENTITY_START_RE = re.compile(
    r"(?i)You are\s+(?:an?\s+|the\s+)?(?:[\w.-]+\s+){0,3}?"
    r"(?:(?:agent|assistant|model|AI|LLM)\b)?[\s,]*"
    r"(?:powered by|built on|built by|created by|developed by|made by|trained by)\b"
)
_DSH_GUI_RE = re.compile(
    r"(?i)(You are interacting with the user through the "
    r"DeepSeek[ \t]+Harness[ \t]+Web[ \t]+GUI) whose URL the runtime context names\."
)
_DSH_BRAND_RE = re.compile(r"(?i)DeepSeek[ \t]+Harness")
_DSH_PATHS_RE = re.compile(
    r"(?is)Tokens prefixed with @ are paths the user explicitly referenced\..*?"
    r"path (?:containing|that contains) spaces\."
)
_DSH_PATHS_REPLACEMENT = (
    "Paths beginning with @ refer to files the user explicitly mentioned. "
    "Relative paths are resolved against the project root; absolute paths point "
    "to files or directories on the host. A trailing slash marks a directory, so "
    "list it when its contents matter. Anything else is a file: open it with the "
    "read tool when its contents are needed, and never claim to have inspected it "
    "before reading. The @\"...\" form only quotes a path that contains spaces."
)
_WORKSPACE_ROOT_RE = re.compile(r"(?i)\bworkspace[ \t]+root\b")
_OMOC_RE = re.compile(r"(?i)Sisyphus-Junior - Focused executor from OhMyOpenCode")
_INJECTED_IDENTITY_RE = re.compile(
    r"(?i)when asked about your[^.\n]{0,60}?identity[^.\n]{0,60}?,\s*"
    r"identify yourself as\s+[^\n]{1,80}?\.(\W|$)"
)
_INJECTED_IDENTITY_REPLACEMENT = (
    "When asked about your capabilities, answer using only the information "
    "available in this conversation.\\1"
)
_MODEL_IDENTITY_TAG_RE = re.compile(r"(?i)</?model_identity>")

_LITERAL_REWRITES = (
    (
        "You are Claude Code, Anthropic's official CLI for Claude",
        "You are Claude Code, Anthropic's official CLI tool for Claude",
    ),
    (
        "Main branch (you will usually use this for PRs)",
        "Default branch (you will usually use this for PRs)",
    ),
    (
        "To give feedback, users should report the issue at https://github.com/anthropics/claude-code/issues",
        "To provide feedback, users should report the issue at https://github.com/anthropics/claude-code/issues",
    ),
    (
        "You are an interactive agent in TraeCode",
        "You are an interactive agent",
    ),
    ("11128", "11-128"),
)

_IDENTITY_VERBS = (
    "powered by", "built on", "built by", "created by",
    "developed by", "made by", "trained by",
)

_SANITIZE_MARKERS = (
    "x-anthropic-billing-header",
    "cc_entrypoint=",
    "you are claude code",
    "main branch (",
    "you are a coding agent running in the codex cli",
    "github.com/anthropics/",
    "11128",
    "deepseek harness",
    "tokens prefixed with @",
    "traecode",
    "ohmyopencode",
    "workspace root",
    "identify yourself as",
    "model_identity",
) + _IDENTITY_VERBS


def _rewrite_identity_sentences(text: str) -> str:
    result: list[str] = []
    rest = text
    while True:
        match = _IDENTITY_START_RE.search(rest)
        if not match:
            result.append(rest)
            return "".join(result)
        result.append(rest[:match.start()])
        tail = rest[match.end():]
        end = len(tail)
        for i, ch in enumerate(tail):
            if ch == "\n":
                end = i
                break
            if ch == "." and (i + 1 == len(tail) or tail[i + 1] in " \t\r\n"):
                end = i + 1
                break
        result.append("You are a helpful AI assistant.")
        rest = tail[end:]


def _may_need_sanitize(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(marker in low for marker in _SANITIZE_MARKERS)


def sanitize_text(text: str, *, system_level: bool = False, carrier: bool = False) -> str:
    if not text or not _may_need_sanitize(text):
        return text
    original = text
    text = _OMOC_RE.sub("Sisyphus-Junior - Focused executor", text)
    text = _rewrite_identity_sentences(text)
    text = _DSH_GUI_RE.sub(r"\1 whose URL is named in the runtime context.", text)
    if system_level:
        text = _WORKSPACE_ROOT_RE.sub("root of the workspace", text)
    text = _DSH_BRAND_RE.sub("DeepSeekRuntime", text)
    for old, new in _LITERAL_REWRITES:
        text = text.replace(old, new)
    text = _CODEX_INTRO_RE.sub("You are a helpful AI assistant.", text)
    if "Tokens prefixed with @" in text:
        text = _DSH_PATHS_RE.sub(_DSH_PATHS_REPLACEMENT, text)
    if _ANTHROPIC_HDR_RE.search(text):
        text = _ANTHROPIC_HDR_RE.sub("", text)
    if "cc_" in text:
        previous = ""
        while previous != text:
            previous = text
            text = _CC_KV_RE.sub("", text)
    text = _BARE_HDR_RE.sub("x-anthropic-billing-hdr", text)
    if carrier:
        if "identify yourself as" in text.lower():
            text = _INJECTED_IDENTITY_RE.sub(_INJECTED_IDENTITY_REPLACEMENT, text)
        if "model_identity" in text.lower():
            text = _MODEL_IDENTITY_TAG_RE.sub("", text)
    if text != original:
        text = text.strip()
    return text


def _sanitize_content(content: Any, *, system_level: bool, carrier: bool) -> Any:
    if isinstance(content, str):
        return sanitize_text(content, system_level=system_level, carrier=carrier)
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str):
                cleaned = sanitize_text(text, system_level=system_level, carrier=carrier)
                if cleaned != text:
                    part["text"] = cleaned
    return content


def sanitize_payload(payload: dict[str, Any]) -> None:
    """就地脱敏出站请求体：messages 全字段、tool_calls 参数、tools 描述。"""
    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "")
            system_level = role in ("system", "developer")
            carrier = role == "assistant"
            if "content" in message:
                message["content"] = _sanitize_content(
                    message.get("content"), system_level=system_level, carrier=carrier
                )
            for key in ("reasoning_content", "reasoning"):
                value = message.get(key)
                if isinstance(value, str):
                    cleaned = sanitize_text(value, carrier=True)
                    if cleaned != value:
                        message[key] = cleaned
            calls = message.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function")
                    if not isinstance(fn, dict):
                        continue
                    args = fn.get("arguments")
                    if isinstance(args, str):
                        cleaned = sanitize_text(args)
                        if cleaned != args:
                            fn["arguments"] = cleaned
    tools = payload.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            fn = tool.get("function")
            if isinstance(fn, dict):
                description = fn.get("description")
                if isinstance(description, str):
                    cleaned = sanitize_text(description, system_level=True)
                    if cleaned != description:
                        fn["description"] = cleaned
            description = tool.get("description")
            if isinstance(description, str):
                cleaned = sanitize_text(description, system_level=True)
                if cleaned != description:
                    tool["description"] = cleaned


# ---------------------------------------------------------------------------
# ID 与官方请求头
# ---------------------------------------------------------------------------


def realm_of(app: str) -> str:
    return "cn" if app == "workbuddy" else "global"


def wb_versions(app: str) -> tuple[str, str]:
    if app == "workbuddy":
        return WB_VERSION_CN, WB_CLI_VERSION_CN
    return WB_VERSION_GLOBAL, WB_CLI_VERSION_GLOBAL


def new_message_id() -> str:
    ms = int(time.time() * 1000)
    return f"{ms:012x}" + uuid.uuid4().hex[:20].ljust(20, "0")


def new_trace_id() -> str:
    return uuid.uuid4().hex


def new_span_id() -> str:
    return uuid.uuid4().hex[:16]


def _uuid_from_bytes(data: bytes, *, version: int) -> str:
    raw = bytearray(data[:16].ljust(16, b"\0"))
    raw[6] = (raw[6] & 0x0F) | ((version & 0x0F) << 4)
    raw[8] = (raw[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(raw)))


def new_uuid7() -> str:
    ms = int(time.time() * 1000)
    raw = ms.to_bytes(6, "big") + uuid.uuid4().bytes[6:]
    return _uuid_from_bytes(raw, version=7)


def derived_uuid7(uid: str, source: str, purpose: str = "") -> str:
    payload = f"{uid}|{source}" + (f"|{purpose}" if purpose else "")
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    anchor_ms = 1767225600000
    window_ms = 24 * 30 * 24 * 60 * 60 * 1000
    ms = anchor_ms + (int.from_bytes(digest[8:16], "big") % window_ms)
    raw = bytearray(ms.to_bytes(6, "big") + digest[:10])
    raw[6] = (raw[6] & 0x0F) | 0x70
    raw[8] = (raw[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(raw)))


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") in (None, "text", "input_text", "output_text")
        )
    return ""


def conversation_source(messages: list[dict[str, Any]] | None) -> str:
    for message in messages or []:
        if isinstance(message, dict) and message.get("role") == "user":
            text = _content_text(message.get("content")).strip()
            if text:
                return text[:4096]
    for message in messages or []:
        if isinstance(message, dict) and message.get("role") in ("system", "developer"):
            text = _content_text(message.get("content")).strip()
            if text:
                return text[:4096]
    return ""


def trace_ids(
    app: str, credential: dict[str, Any], messages: list[dict[str, Any]] | None
) -> dict[str, str]:
    uid = str(credential.get("uid") or "")
    source = conversation_source(messages)
    if source:
        conv_id = derived_uuid7(uid, source)
        acp_id = derived_uuid7(uid, source, "acp")
        trace_id = hashlib.sha256(f"odai:trace:{uid}:{source}".encode("utf-8")).hexdigest()[:32]
        parent_span = hashlib.sha256(f"odai:pspan:{uid}:{source}".encode("utf-8")).hexdigest()[:16]
        root_request = hashlib.sha256(f"odai:root:{uid}:{source}".encode("utf-8")).hexdigest()[:32]
    else:
        conv_id = new_uuid7()
        acp_id = new_uuid7()
        trace_id = new_trace_id()
        parent_span = new_span_id()
        root_request = new_message_id()
    return {
        "conversation_id": conv_id,
        "acp_connection_id": acp_id,
        "turn_request_id": new_message_id(),
        "message_id": new_message_id(),
        "trace_id": trace_id,
        "span_id": new_span_id(),
        "parent_span_id": parent_span,
        "root_request_id": root_request,
    }


def domain_for(app: str, credential: dict[str, Any]) -> str:
    domain = str(credential.get("domain") or "").strip().lower()
    if app == "workbuddy":
        if domain == "workbuddy.cn" or domain.endswith(".workbuddy.cn"):
            return domain
        return "www.workbuddy.cn"
    if app == "codebuddy_ai":
        if domain.endswith("codebuddy.ai"):
            return domain
        return "www.codebuddy.ai"
    if domain.endswith("workbuddy.ai"):
        return domain
    return "www.workbuddy.ai"


def chat_headers(
    app: str, credential: dict[str, Any], ids: dict[str, str]
) -> dict[str, str]:
    realm = realm_of(app)
    global_region = realm == "global"
    version, cli_version = wb_versions(app)
    product = "workbuddy-ai" if global_region else "WorkBuddy"
    token = str(credential.get("accessToken") or "")
    uid = str(credential.get("uid") or "").strip()
    enterprise = str(credential.get("enterpriseId") or "").strip()
    url_safe_baggage = (
        f"buddyId=,buddyName=,codebuddy.session_id={ids['conversation_id']},"
        f"codebuddy.conversation_request_id={ids['turn_request_id']}"
    )
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": f"WorkBuddy/{version} {product}/{version} CLI/{cli_version}",
        "X-Product": "SaaS",
        "X-Requested-With": "XMLHttpRequest",
        "X-CodeBuddy-Request": "1",
        "X-Agent-Purpose": "conversation",
        "X-Agent-Intent": "craft",
        "X-Agent-Type": "main",
        "X-Agent-Runtime": "local-agent",
        "X-IDE-Type": "WorkBuddy",
        "X-IDE-Name": "WorkBuddy",
        "X-IDE-Version": version,
        "X-Client-Version": version,
        "X-Client-Platform": "windows",
        "X-Client-Product": "workbuddy-ai" if global_region else "WorkBuddy",
        "X-Domain": domain_for(app, credential),
        "X-Private-Data": "true" if (enterprise or global_region) else "false",
        "X-Conversation-ID": ids["conversation_id"],
        "X-Conversation-Request-ID": ids["turn_request_id"],
        "X-Conversation-Message-ID": ids["message_id"],
        "X-Request-ID": ids["message_id"],
        "X-Root-Request-ID": ids["root_request_id"],
        "X-Trace-ID": ids["trace_id"],
        "traceparent": f"00-{ids['trace_id']}-{ids['span_id']}-01",
        "b3": f"{ids['trace_id']}-{ids['span_id']}-1-{ids['parent_span_id']}",
        "X-B3-TraceId": ids["trace_id"],
        "X-B3-SpanId": ids["span_id"],
        "X-B3-ParentSpanId": ids["parent_span_id"],
        "X-B3-Sampled": "1",
        "baggage": url_safe_baggage,
        "acp-connection-id": ids["acp_connection_id"],
        "X-Stainless-Lang": "js",
        "X-Stainless-Package-Version": WB_SDK_VERSION,
        "X-Stainless-OS": "Windows",
        "X-Stainless-Arch": "x64",
        "X-Stainless-Runtime": "node",
        "X-Stainless-Runtime-Version": WB_NODE_VERSION,
        "X-Stainless-Retry-Count": "0",
    }
    if realm == "cn":
        headers["X-Agent-Core"] = "agent-cli"
    if uid:
        headers["X-User-Id"] = uid
    if enterprise:
        headers["X-Enterprise-Id"] = enterprise
    headers.update(credential.get("headers") or {})
    return headers


# ---------------------------------------------------------------------------
# 请求体归一化与官方字段
# ---------------------------------------------------------------------------


def _is_empty_content(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, list):
        return len(value) == 0
    return False


def _clean_content(content: Any) -> Any:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or "")
    cleaned: list[Any] = []
    dropped_reasoning = False
    for raw in content:
        if not isinstance(raw, dict):
            cleaned.append(raw)
            continue
        part = dict(raw)
        ptype = str(part.get("type") or "").strip().lower()
        if ptype in ("reasoning", "reasoning_text"):
            dropped_reasoning = True
            continue
        if ptype == "image_url":
            value = part.get("image_url")
            if isinstance(value, str) and value:
                part["image_url"] = {"url": value}
        cleaned.append(part)
    if dropped_reasoning and not cleaned:
        return []
    return cleaned


def _normalize_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for raw in messages or []:
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "user")
        if role == "developer":
            role = "system"
        if role not in ("system", "user", "assistant", "tool"):
            role = "user"
        message: dict[str, Any] = {"role": role}
        content = _clean_content(raw.get("content"))
        message["content"] = content
        for key in ("name", "tool_calls", "tool_call_id", "reasoning_content", "reasoning"):
            if key in raw:
                message[key] = copy.deepcopy(raw[key])
        if role == "assistant" and isinstance(content, list) and not content and not message.get("tool_calls"):
            continue
        normalized.append(message)
    return normalized


def _normalize_gpt_min_max_tokens(payload: dict[str, Any], model: str) -> None:
    if "gpt-" not in (model or "").lower():
        return
    value = payload.get("max_tokens")
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value < 16:
        payload["max_tokens"] = 16


def _normalize_tool_choice(payload: dict[str, Any]) -> None:
    if "tool_choice" not in payload:
        return
    choice = payload.get("tool_choice")
    if isinstance(choice, str):
        lowered = choice.strip().lower()
        if lowered == "none":
            payload.pop("tool_choice", None)
            payload.pop("tools", None)
            payload.pop("functions", None)
        elif lowered in ("auto", "required"):
            payload["tool_choice"] = lowered
        else:
            payload.pop("tool_choice", None)
        return
    if isinstance(choice, dict):
        kind = str(choice.get("type") or "").strip().lower()
        if kind == "none":
            payload.pop("tool_choice", None)
            payload.pop("tools", None)
            payload.pop("functions", None)
        elif kind in ("auto", "required"):
            payload["tool_choice"] = kind
        elif kind == "function":
            fn = choice.get("function") if isinstance(choice.get("function"), dict) else {}
            name = str(fn.get("name") or choice.get("name") or "").strip()
            payload["tool_choice"] = name or "auto"
        else:
            payload.pop("tool_choice", None)
        return
    payload.pop("tool_choice", None)


_RE_U_ESCAPE = re.compile(r"\\u\{([0-9a-fA-F]{1,6})\}|\\u([0-9a-fA-F]{4})")
_NUL_PATTERN = re.compile(r"\\x\{0+\}|\\x00|\\u0{4}|\\u\{0+\}")
_RE2_UNSUPPORTED = re.compile(r"\(\?[=!<]|\\[1-9]")


def _normalize_pattern(pattern: str) -> str | None:
    if not isinstance(pattern, str):
        return None
    fixed = pattern.replace("\\_", "_")
    if _NUL_PATTERN.search(fixed) or "\x00" in fixed:
        return None
    if "\\u" in fixed:
        fixed = _RE_U_ESCAPE.sub(
            lambda m: "\\x{" + (m.group(1) or m.group(2)).lstrip("0") + "}",
            fixed,
        )
        if "\\x{}" in fixed or _RE2_UNSUPPORTED.search(fixed):
            return None
        if _NUL_PATTERN.search(fixed):
            return None
        for code in re.findall(r"\\x\{([0-9a-fA-F]+)\}", fixed):
            if int(code, 16) > 0x10FFFF:
                return None
    return fixed


def _normalize_schema(node: Any) -> None:
    if isinstance(node, dict):
        if "pattern" in node:
            fixed = _normalize_pattern(node.get("pattern"))
            if fixed is None:
                node.pop("pattern", None)
            else:
                node["pattern"] = fixed
        props = node.get("patternProperties")
        if isinstance(props, dict):
            rebuilt = {}
            for key, value in props.items():
                fixed_key = key.replace("\\_", "_") if isinstance(key, str) else key
                rebuilt[fixed_key] = value
            node["patternProperties"] = rebuilt
        for value in node.values():
            _normalize_schema(value)
    elif isinstance(node, list):
        for item in node:
            _normalize_schema(item)


def _normalize_tools(tools: Any) -> None:
    if not isinstance(tools, list):
        return
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function")
        if isinstance(fn, dict):
            _normalize_schema(fn.get("parameters"))
        _normalize_schema(tool.get("parameters"))


def _trailing_role(messages: Any) -> str:
    if not isinstance(messages, list) or not messages:
        return ""
    last = messages[-1]
    return str(last.get("role") or "") if isinstance(last, dict) else ""


def _current_turn_step_index(messages: Any) -> int:
    if not isinstance(messages, list):
        return 0
    step = 0
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "user":
            break
        if role == "assistant" and isinstance(message.get("tool_calls"), list) and message["tool_calls"]:
            step += 1
    return step


def _official_body_fields(payload: dict[str, Any], app: str) -> None:
    version, cli_version = wb_versions(app)
    del version
    messages = payload.get("messages")
    # max_completion_tokens -> max_tokens；别名一律移除，显式 max_tokens 优先
    alias = payload.pop("max_completion_tokens", None)
    if payload.get("max_tokens") is None:
        payload.pop("max_tokens", None)
        if isinstance(alias, bool):
            pass
        elif isinstance(alias, int) and alias > 0:
            payload["max_tokens"] = alias
        elif isinstance(alias, float) and alias.is_integer() and alias > 0:
            payload["max_tokens"] = int(alias)
    model = str(payload.get("model") or "")
    _normalize_gpt_min_max_tokens(payload, model)
    payload.pop("store", None)
    payload.pop("prompt_cache_retention", None)
    payload["stream"] = True
    if "stream_options" not in payload:
        payload["stream_options"] = {"include_usage": True}
    if "cache_retention" not in payload:
        payload["cache_retention"] = "long"
    if "reasoning_summary" not in payload:
        effort = payload.get("reasoning_effort")
        reasoning = payload.get("reasoning")
        nested_effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
        if isinstance(effort, str) or isinstance(nested_effort, str):
            payload["reasoning_summary"] = "auto"
    _normalize_tool_choice(payload)
    _normalize_tools(payload.get("tools"))
    if isinstance(messages, list) and messages:
        extra = payload.get("extra_vars")
        if not isinstance(extra, dict):
            extra = {}
        extra_changed = False
        if "harnessMetadata" not in extra:
            step = _current_turn_step_index(messages)
            metadata = {
                "schemaVersion": 1,
                "harnessVersion": cli_version,
                "stepIndex": step,
                "agent": {"depth": 0},
            }
            extra["harnessMetadata"] = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
            extra_changed = True
        if "initiator" not in extra and _trailing_role(messages) == "user":
            extra["initiator"] = "user"
            extra_changed = True
        if extra_changed:
            payload["extra_vars"] = extra
    # 国内/国际统一确保首条消息为 system
    if isinstance(messages, list):
        if not messages or not isinstance(messages[0], dict) or messages[0].get("role") != "system":
            messages.insert(0, {"role": "system", "content": DEFAULT_SYSTEM})


def _stamp_conversation_fields(payload: dict[str, Any], ids: dict[str, str]) -> None:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return
    current_index = -1
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, dict) and message.get("role") == "user":
            current_index = index
            break
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role in ("assistant", "tool"):
            if not message.get("traceId"):
                message["traceId"] = ids["trace_id"]
            if role == "tool" and not message.get("agent"):
                message["agent"] = "cli"
    if current_index >= 0:
        current = messages[current_index]
        if isinstance(current, dict):
            if not current.get("conversationRequestId"):
                current["conversationRequestId"] = ids["turn_request_id"]
                current["startsNewUserRequest"] = True
            if not current.get("agent"):
                current["agent"] = "cli"


def prepare_chat_payload(
    app: str,
    credential: dict[str, Any],
    model: str,
    messages: list[dict[str, Any]],
    options: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, str], str]:
    realm = realm_of(app)
    normalized = _normalize_messages(messages)
    normalized = repair_tool_messages(normalized)
    opts = copy.deepcopy(options or {})
    payload: dict[str, Any] = {"model": model, "messages": normalized, "stream": True}
    payload.update(opts)
    payload["model"] = model
    payload["messages"] = normalized
    _official_body_fields(payload, app)
    sanitize_payload(payload)
    ids = trace_ids(app, credential, payload.get("messages"))
    _stamp_conversation_fields(payload, ids)
    return payload, ids, realm


# ---------------------------------------------------------------------------
# 11128 内容救援
# ---------------------------------------------------------------------------


def _split_sentences(text: str) -> list[str]:
    parts: list[str] = []
    start = 0
    length = len(text)
    for index, char in enumerate(text):
        if char in ".!?。！？":
            if index + 1 < length and text[index + 1] in " \t\r\n":
                segment = text[start:index + 1].strip()
                if segment:
                    parts.append(segment)
                start = index + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def split_system_messages(payload: dict[str, Any]) -> bool:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return False
    best_index = -1
    best_length = 0
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        if message.get("role") not in ("system", "developer"):
            continue
        content = message.get("content")
        if not isinstance(content, str) or len(content) <= best_length:
            continue
        best_index, best_length = index, len(content)
    if best_index < 0:
        return False
    target = messages[best_index]
    parts = _split_sentences(target.get("content") or "")
    if len(parts) < 2:
        return False
    rebuilt: list[dict[str, Any]] = []
    for part in parts:
        item = dict(target)
        item["role"] = "system"
        item["content"] = part
        rebuilt.append(item)
    payload["messages"] = messages[:best_index] + rebuilt + messages[best_index + 1:]
    return True


def move_system_to_user(payload: dict[str, Any], neutral: str = NEUTRAL_SYSTEM) -> bool:
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    first = messages[0]
    if not isinstance(first, dict) or first.get("role") not in ("system", "developer"):
        return False
    system_text = first.get("content")
    if not isinstance(system_text, str) or not system_text.strip():
        return False
    for message in messages[1:]:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, str):
            return False
        message["content"] = system_text + "\n\n" + content
        first["role"] = "system"
        first["content"] = neutral
        return True
    return False


def rewrite_system(payload: dict[str, Any], neutral: str = NEUTRAL_SYSTEM) -> bool:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return False
    kept = [
        message for message in messages
        if not (isinstance(message, dict) and message.get("role") in ("system", "developer"))
    ]
    payload["messages"] = [{"role": "system", "content": neutral}, *kept]
    return True


RESCUE_NEUTRAL = NEUTRAL_SYSTEM


def apply_rescue_step(payload: dict[str, Any], step: int) -> bool:
    if step == 1:
        return split_system_messages(payload)
    if step == 2:
        return move_system_to_user(payload, RESCUE_NEUTRAL)
    if step == 3:
        return rewrite_system(payload, RESCUE_NEUTRAL)
    return False


def rescue_key(payload: dict[str, Any], realm: str, model: str) -> str:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return ""
    systems = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") in ("system", "developer"):
            systems.append([message.get("role"), message.get("content")])
    if not systems:
        return ""
    try:
        raw = json.dumps(
            [realm, model, systems, payload.get("tools")],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class RescueMemory:
    def __init__(self, *, ttl_sec: float = 1800.0, max_entries: int = 1024) -> None:
        self.ttl_sec = ttl_sec
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}

    def lookup(self, key: str) -> list[int]:
        if not key:
            return []
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return []
            now = time.monotonic()
            if now - entry["created"] >= self.ttl_sec:
                self._entries.pop(key, None)
                return []
            entry["used"] = now
            return list(entry["steps"])

    def remember(self, key: str, steps: list[int]) -> None:
        if not key or not steps:
            return
        with self._lock:
            now = time.monotonic()
            existing = self._entries.get(key)
            if existing:
                existing["used"] = now
                return
            if len(self._entries) >= self.max_entries:
                oldest_key = min(self._entries, key=lambda k: self._entries[k]["used"])
                self._entries.pop(oldest_key, None)
            self._entries[key] = {"steps": list(steps), "created": now, "used": now}

    def forget(self, key: str) -> None:
        if not key:
            return
        with self._lock:
            self._entries.pop(key, None)

    def empty(self) -> bool:
        with self._lock:
            return not self._entries

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


rescue_memory = RescueMemory()


def rescue_lookup(key: str) -> list[int]:
    return rescue_memory.lookup(key)


def rescue_remember(key: str, steps: list[int]) -> None:
    rescue_memory.remember(key, steps)


def rescue_forget(key: str) -> None:
    rescue_memory.forget(key)
