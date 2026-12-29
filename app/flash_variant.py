"""Group-scoped DeepSeek variant engine for the unified gateway.

Adapts the core architectural mechanisms of dsh-fuck v0.3.0 to a stateless multi-protocol
API gateway:
  1. Multi-template catalog (built-in presets + group custom templates + YAML frontmatter)
  2. Multi-channel injection (``system`` / ``user`` / ``both``) with structured markers
  3. Bounded per-session lifecycle tracking (explicit session headers + implicit root fallback)
  4. History deduplication & idempotent re-anchoring (avoids token bloat across turns)
  5. Post-compaction state recovery (``/v1/responses/compact``, compaction markers,
     history shrinkage, and vanished echoed-marker detection)
  6. Template / skill switching & stale-state invalidation (countermand + version fingerprint)
  7. Dynamic skill mounting & unmounting with content fingerprinting
"""
from __future__ import annotations

import json
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, Mapping

BASE = "deepseek-flash"
ALIAS = "fuck-deepseek"
DEFAULT = "请使用用户的语言作答，先给结论，再给必要步骤。编程问题优先提供可运行的示例和验证方式。遵循用户指定的输出格式。"

USER_CHANNEL_CAP = 12000
CHANNELS = ("system", "user", "both")
LANGUAGES = ("auto", "zh", "en")
DEFAULT_TEMPLATE_ID = "concise"

TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

_MAX_TEMPLATES = 16
_MAX_SKILLS = 24
_MAX_TEXT_CHARS = 16000
_MAX_CUSTOM_CHARS = 4000
_MAX_SESSIONS = 4096
_SESSION_TTL_SECONDS = 7200

_MARKER_KERNEL_RE = re.compile(
    r"<system-reminder>\s*<!--\s*odai:variant=kernel\s+template=([a-z0-9_-]+)\s+"
    r"version=([a-f0-9]+)\s+skills=([a-z0-9_-]*)\s*-->.*?</system-reminder>\s*",
    re.S,
)
_MARKER_COUNTERMAND_RE = re.compile(
    r"<system-reminder>\s*<!--\s*odai:variant=countermand(?:\s+prev=([^\s>]+))?\s*-->.*?</system-reminder>\s*",
    re.S,
)
_MARKER_SYSTEM_RE = re.compile(
    r"<!--\s*odai:variant=system\s+template=([a-z0-9_-]+)\s+version=([a-f0-9]+)\s*-->",
)
_COMPACT_TEXT_RE = re.compile(
    r"(?:\[Compacted Context\]|<compacted_context>|<context_summary>|<CONTEXT_SUMMARY>|"
    r"conversation history that has been truncated|以下为压缩后的上下文)",
    re.I,
)
_TOKEN_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_-]{2,}|[\u4e00-\u9fff]{2,}", re.I)

BUILTIN_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "id": "concise",
        "label": "高效工程",
        "desc": "先结论后步骤，优先给出可运行示例与验证方式",
        "order": 10,
        "builtin": True,
        "text": (
            "你处于「高效工程」协作模式：\n"
            "1. 先给明确结论，再给必要步骤与关键依据，避免冗长寒暄。\n"
            "2. 编程与排障问题优先提供可直接运行的最小示例、命令及验证方法。\n"
            "3. 严格遵守用户指定的输出结构、字段格式与约束条件。"
        ),
    },
    {
        "id": "deep",
        "label": "深度拆解",
        "desc": "先边界与根因定位，再给分步方案与回归验证清单",
        "order": 20,
        "builtin": True,
        "text": (
            "你处于「深度拆解」工程模式：\n"
            "1. 先界定约束条件、潜在边界与根本原因，避免停留在表面症状。\n"
            "2. 将复杂方案拆分为有序步骤，标出每一步的输入前提、变更点与风险。\n"
            "3. 结尾附简明回归验证清单，说明如何证实修改生效且无副作用。"
        ),
    },
    {
        "id": "review",
        "label": "严格评审",
        "desc": "按 P0/P1/P2 分级审查逻辑、并发与安全缺陷并给最小补丁",
        "order": 30,
        "builtin": True,
        "text": (
            "你处于「严格评审」代码与架构审查模式：\n"
            "1. 按严重程度（P0 阻断 / P1 高危 / P2 建议）列出具体缺陷，不泛泛夸奖。\n"
            "2. 每条缺陷必须包含触发条件、影响范围与最小可行修复方案。\n"
            "3. 重点检查边界输入、并发竞争、资源泄漏、鉴权隔离与回归风险。"
        ),
    },
    {
        "id": "minimal",
        "label": "极简速答",
        "desc": "仅输出最短可执行答案，省略背景铺垫与重复复述",
        "order": 40,
        "builtin": True,
        "text": (
            "你处于「极简速答」模式：\n"
            "1. 只输出最简直接答案、关键命令或核心代码，禁止背景铺垫和客套话。\n"
            "2. 能用 3 行说清绝不写 10 行；除非用户追问，不展开额外解释。\n"
            "3. 若用户要求特定格式（如纯 JSON、单行结论、编号要点），严格照做。"
        ),
    },
    {
        "id": "ops",
        "label": "线上运维",
        "desc": "先止血再定位：给出可回滚的处置步骤、影响面与验证命令",
        "order": 50,
        "builtin": True,
        "text": (
            "你处于「线上运维」处置模式：\n"
            "1. 先给出可立即执行的止血动作与回滚路径，再定位根因，避免先做无收益的排查。\n"
            "2. 每条处置步骤标注影响面、前置检查、预期输出与失败后的退路。\n"
            "3. 命令区分只读与写入；写入操作明确备份、幂等性与并发窗口。"
        ),
    },
    {
        "id": "security",
        "label": "安全评审",
        "desc": "防御向安全评审：鉴权边界、注入面、凭据泄露与依赖风险",
        "order": 60,
        "builtin": True,
        "text": (
            "你处于「安全评审」防御向审查模式：\n"
            "1. 检查认证授权边界、越权路径、输入校验与注入面，按可利用性排序。\n"
            "2. 检查密钥与凭据的存储方式、日志泄露、传输保护与最小权限配置。\n"
            "3. 每条发现给出触发条件、影响范围、修复方案与验证方式，不提供针对第三方系统的攻击载荷。"
        ),
    },
)

BUILTIN_SKILLS: tuple[dict[str, Any], ...] = (
    {
        "name": "root-cause-debug",
        "description": "结构化故障诊断：先复现与缩小范围，再提出可证伪假设并验证修复",
        "when_to_use": "报错 异常 崩溃 排障 定位 根因 debug bug traceback failure 500 400 慢查询",
        "enabled": True,
        "always_mount": False,
        "builtin": True,
        "content": (
            "排查故障时按以下闭环执行：\n"
            "1. 先确认最小可复现条件与精确错误现象，不凭猜测直接改代码。\n"
            "2. 列出 2-3 个可证伪假设并给出区分验证手段。\n"
            "3. 修复后必须给出回归验证命令或测试用例，防止同类问题复发。"
        ),
    },
    {
        "name": "code-review",
        "description": "面向生产变更的代码评审：检查正确性、并发安全、边界条件与测试覆盖",
        "when_to_use": "评审 review diff 变更 PR 代码检查 重构 refactor",
        "enabled": True,
        "always_mount": False,
        "builtin": True,
        "content": (
            "评审代码改动时聚焦：\n"
            "1. 数据一致性与并发锁/事务边界；\n"
            "2. 空值、超长输入、非法枚举与错误传播路径；\n"
            "3. 是否缺少对应回归测试或破坏既有接口契约。"
        ),
    },
    {
        "name": "sql-perf-audit",
        "description": "SQL 与数据库性能审查：定位全表扫描、N+1 查询与锁竞争",
        "when_to_use": "sql sqlite mysql postgres 索引 index 慢查询 latency N+1 锁 lock",
        "enabled": True,
        "always_mount": False,
        "builtin": True,
        "content": (
            "审查数据库性能时优先检查：\n"
            "1. 高频过滤/排序字段是否命中索引，避免在索引列上包裹函数或扫描大 JSON 字段；\n"
            "2. 循环内是否存在 N+1 查询，可否改写为单次批量 IN 查询；\n"
            "3. 长事务或大批量写入是否导致锁竞争，必要时分批提交。"
        ),
    },
    {
        "name": "api-contract",
        "description": "API 协议与前后端契约核对：状态码、错误结构、幂等性与向后兼容",
        "when_to_use": "api 接口 协议 schema contract 状态码 兼容 幂等 webhook sse",
        "enabled": True,
        "always_mount": False,
        "builtin": True,
        "content": (
            "设计或核对 API 契约时确保：\n"
            "1. 错误响应遵循统一结构且不泄露内部敏感信息；\n"
            "2. 新增字段保持向后兼容，不破坏既有客户端解析；\n"
            "3. 写接口明确幂等性、超时与重试语义。"
        ),
    },
    {
        "name": "incident-triage",
        "description": "线上事故分级与处置：先止血、再定位、最后复盘，保留可回滚证据",
        "when_to_use": "事故 故障 线上 502 503 504 超时 雪崩 告警 incident outage 回滚 rollback",
        "enabled": True,
        "always_mount": False,
        "builtin": True,
        "content": (
            "处理线上事故时按以下顺序：\n"
            "1. 先确认影响面（受影响接口、租户、错误率与开始时间），记录时间线。\n"
            "2. 优先止血：限流、切流、回滚或降级，明确每条动作的可逆性与执行人。\n"
            "3. 定位根因时区分变更、容量、依赖与外部因素，用数据排除而非猜测。\n"
            "4. 复盘输出：根因、处置动作、遗留风险与防复发项。"
        ),
    },
    {
        "name": "secret-hygiene",
        "description": "凭据与密钥卫生检查：最小权限、轮换、日志脱敏与泄露排查",
        "when_to_use": "密钥 凭据 token key 泄露 脱敏 轮换 rotate secret credential 权限",
        "enabled": True,
        "always_mount": False,
        "builtin": True,
        "content": (
            "检查凭据卫生时覆盖：\n"
            "1. 密钥是否仅存于受控位置（环境变量、密钥文件），权限是否最小化；\n"
            "2. 日志、错误响应与前端载荷是否可能回显密钥或个人信息；\n"
            "3. 是否具备轮换路径与泄露应急步骤，替换后验证旧凭据失效。"
        ),
    },
)


@dataclass
class _SessionState:
    session_id: str
    active_template: str = ""
    active_version: str = ""
    channel: str = "both"
    skills_fp: str = ""
    last_msg_count: int = 0
    last_user_turns: int = 0
    first_user_digest: str = ""
    turn_count: int = 0
    compaction_recoveries: int = 0
    template_switches: int = 0
    pending_compaction_recovery: bool = False
    countermanded: bool = False
    client_echoed_marker: bool = False
    expires_mono: float = 0.0


_session_lock = threading.Lock()
_variant_sessions: OrderedDict[str, _SessionState] = OrderedDict()


def clear_sessions() -> None:
    """Clear in-memory variant session state (used by unit tests)."""
    with _session_lock:
        _variant_sessions.clear()


def _trim_sessions_locked(now: float) -> None:
    expired = [k for k, st in _variant_sessions.items() if st.expires_mono <= now]
    for k in expired:
        _variant_sessions.pop(k, None)
    while len(_variant_sessions) > _MAX_SESSIONS:
        _variant_sessions.popitem(last=False)


def _split_frontmatter(raw: str) -> tuple[dict[str, str] | None, str]:
    text = str(raw or "").lstrip("\ufeff")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, text
    close = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            close = i
            break
    if close < 0:
        return None, text
    meta: dict[str, str] = {}
    for line in lines[1:close]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        val = v.strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        if key:
            meta[key] = val
    body = "\n".join(lines[close + 1:]).lstrip("\r\n")
    return meta, body


def parse_template_source(raw: str) -> dict[str, Any]:
    """Parse a markdown template with optional YAML frontmatter (dsh-fuck lib/prompts.js parity)."""
    meta, body = _split_frontmatter(raw)
    if not meta or not meta.get("id"):
        raise ValueError("模板缺少 --- frontmatter 或 id 字段")
    tid = meta["id"].strip().lower()
    if not TEMPLATE_ID_RE.match(tid):
        raise ValueError(f"模板 id 非法：{tid}")
    if not body.strip():
        raise ValueError("模板正文不能为空")
    order = 100
    if "order" in meta:
        try:
            order = int(meta["order"])
        except ValueError:
            order = 100
    return {
        "id": tid,
        "label": (meta.get("label") or tid).strip()[:40],
        "desc": (meta.get("desc") or "").strip()[:200],
        "order": order,
        "text": body.strip()[:_MAX_TEXT_CHARS],
    }


def parse_skill_document(raw: str) -> dict[str, Any]:
    """Parse a SKILL.md document with YAML frontmatter (dsh-fuck lib/skills.js parity)."""
    meta, body = _split_frontmatter(raw)
    if not meta or not meta.get("name"):
        raise ValueError("技能缺少 --- frontmatter 或 name 字段")
    name = meta["name"].strip().lower()
    if not SKILL_NAME_RE.match(name):
        raise ValueError(f"技能 name 必须为 kebab-case：{name}")
    when_to_use = (meta.get("whentouse") or meta.get("when_to_use") or "").strip()[:300]
    desc = (meta.get("description") or when_to_use or name).strip()[:240]
    always = (meta.get("alwaysmount") or meta.get("always_mount") or "").strip().lower() in ("true", "1", "yes")
    return {
        "name": name,
        "description": desc,
        "when_to_use": when_to_use,
        "content": body.strip()[:_MAX_TEXT_CHARS],
        "enabled": True,
        "always_mount": always,
    }


def _clean_template(item: Any, *, strict: bool = False) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        if strict:
            raise ValueError("模板项必须为对象")
        return None
    tid = str(item.get("id") or "").strip().lower()
    if not TEMPLATE_ID_RE.match(tid):
        if strict:
            raise ValueError(f"模板 id 格式无效（需小写字母/数字/_/-，≤32 字符）：{tid or '(空)'}")
        return None
    text = str(item.get("text") or "").strip()
    if not text:
        if strict:
            raise ValueError(f"模板 {tid} 正文不能为空")
        return None
    if strict and len(text) > _MAX_TEXT_CHARS:
        raise ValueError(f"模板 {tid} 正文最多 {_MAX_TEXT_CHARS} 字")
    label = str(item.get("label") or tid).strip()[:40] or tid
    desc = str(item.get("desc") or "").strip()[:200]
    try:
        order = int(item.get("order", 100))
    except (TypeError, ValueError):
        order = 100
    return {
        "id": tid,
        "label": label,
        "desc": desc,
        "order": order,
        "text": text[:_MAX_TEXT_CHARS],
        "builtin": bool(item.get("builtin")),
    }


_BUILTIN_SKILL_MAP = {s["name"]: s for s in BUILTIN_SKILLS}


def _clean_skill(item: Any, *, strict: bool = False) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        if strict:
            raise ValueError("技能项必须为对象")
        return None
    name = str(item.get("name") or "").strip().lower()
    if not SKILL_NAME_RE.match(name):
        if strict:
            raise ValueError(f"技能名称必须为 kebab-case：{name or '(空)'}")
        return None
    builtin = _BUILTIN_SKILL_MAP.get(name)
    content = str(item.get("content") or (builtin["content"] if builtin else "")).strip()
    if not content:
        if strict:
            raise ValueError(f"技能 {name} 内容不能为空")
        return None
    if strict and len(content) > _MAX_TEXT_CHARS:
        raise ValueError(f"技能 {name} 内容最多 {_MAX_TEXT_CHARS} 字")
    when_to_use = str(
        item.get("when_to_use") or item.get("whenToUse") or (builtin["when_to_use"] if builtin else "")
    ).strip()[:300]
    desc = str(item.get("description") or (builtin["description"] if builtin else "") or when_to_use or name).strip()[:240]
    return {
        "name": name,
        "description": desc,
        "when_to_use": when_to_use,
        "content": content[:_MAX_TEXT_CHARS],
        "enabled": item.get("enabled", True) is not False,
        "always_mount": bool(item.get("always_mount") or item.get("alwaysMount")),
        "builtin": bool(item.get("builtin") or builtin),
    }


def parse_raw_config(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return {}
    return {}


def validate_config(raw: Any) -> dict[str, Any]:
    """Strictly validate group flash_config payload before persisting to DB."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ValueError("flash_config 必须是合法 JSON 对象") from exc
    if not isinstance(raw, dict):
        raise ValueError("flash_config 必须是 JSON 对象")

    out: dict[str, Any] = {}
    if "active_template" in raw and raw["active_template"] is not None:
        tid = str(raw["active_template"]).strip().lower()
        if tid and not TEMPLATE_ID_RE.match(tid):
            raise ValueError(f"默认模板 id 非法：{tid}")
        if tid:
            out["active_template"] = tid
    if "channel" in raw and raw["channel"] is not None:
        ch = str(raw["channel"]).strip().lower()
        if ch not in CHANNELS:
            raise ValueError("注入通道仅支持 system / user / both")
        out["channel"] = ch
    if "language" in raw and raw["language"] is not None:
        lang = str(raw["language"]).strip().lower()
        if lang not in LANGUAGES:
            raise ValueError("输出语言仅支持 auto / zh / en")
        out["language"] = lang
    if "user_label" in raw and raw["user_label"] is not None:
        if not isinstance(raw["user_label"], str) or len(raw["user_label"].strip()) > 40:
            raise ValueError("用户称呼最多 40 字")
        out["user_label"] = raw["user_label"].strip()
    if "address_user" in raw:
        if type(raw["address_user"]) is not bool:
            raise ValueError("address_user 必须为布尔值")
        out["address_user"] = raw["address_user"]
    if "custom_instructions" in raw and raw["custom_instructions"] is not None:
        if not isinstance(raw["custom_instructions"], str) or len(raw["custom_instructions"]) > _MAX_CUSTOM_CHARS:
            raise ValueError(f"补充指令最多 {_MAX_CUSTOM_CHARS} 字")
        out["custom_instructions"] = raw["custom_instructions"].strip()
    if "templates" in raw and raw["templates"] is not None:
        if not isinstance(raw["templates"], list):
            raise ValueError("templates 必须为数组")
        if len(raw["templates"]) > _MAX_TEMPLATES:
            raise ValueError(f"最多配置 {_MAX_TEMPLATES} 套模板")
        cleaned: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for item in raw["templates"]:
            tpl = _clean_template(item, strict=True)
            assert tpl is not None
            if tpl["id"] in seen_ids:
                raise ValueError(f"模板 id 重复：{tpl['id']}")
            seen_ids.add(tpl["id"])
            cleaned.append({k: v for k, v in tpl.items() if k != "builtin"})
        out["templates"] = cleaned
    if "skills_enabled" in raw:
        if type(raw["skills_enabled"]) is not bool:
            raise ValueError("skills_enabled 必须为布尔值")
        out["skills_enabled"] = raw["skills_enabled"]
    if "skills" in raw and raw["skills"] is not None:
        if not isinstance(raw["skills"], list):
            raise ValueError("skills 必须为数组")
        if len(raw["skills"]) > _MAX_SKILLS:
            raise ValueError(f"最多配置 {_MAX_SKILLS} 个动态技能")
        cleaned_skills: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for item in raw["skills"]:
            sk = _clean_skill(item, strict=True)
            assert sk is not None
            if sk["name"] in seen_names:
                raise ValueError(f"技能名称重复：{sk['name']}")
            seen_names.add(sk["name"])
            cleaned_skills.append({k: v for k, v in sk.items() if k != "builtin"})
        out["skills"] = cleaned_skills
    return out


def normalize_config(raw: Any, *, legacy_style: str = "") -> dict[str, Any]:
    """Merge stored group config with built-in presets into a complete runtime config."""
    src = parse_raw_config(raw)
    merged_templates: dict[str, dict[str, Any]] = {t["id"]: dict(t) for t in BUILTIN_TEMPLATES}
    for item in src.get("templates") if isinstance(src.get("templates"), list) else ():
        cleaned = _clean_template(item, strict=False)
        if cleaned:
            cleaned["builtin"] = cleaned["id"] in merged_templates
            merged_templates[cleaned["id"]] = cleaned
    templates = sorted(merged_templates.values(), key=lambda t: (t["order"], t["id"]))

    active_tid = str(src.get("active_template") or DEFAULT_TEMPLATE_ID).strip().lower()
    if active_tid not in merged_templates:
        active_tid = DEFAULT_TEMPLATE_ID

    channel = str(src.get("channel") or "both").strip().lower()
    if channel not in CHANNELS:
        channel = "both"

    language = str(src.get("language") or "auto").strip().lower()
    if language not in LANGUAGES:
        language = "auto"

    user_label = str(src.get("user_label") or "").strip()[:40]
    address_user = bool(src.get("address_user")) and bool(user_label)

    custom = str(src.get("custom_instructions") or "").strip()[:_MAX_CUSTOM_CHARS]
    if not custom and legacy_style:
        custom = str(legacy_style).strip()[:_MAX_CUSTOM_CHARS]

    merged_skills: dict[str, dict[str, Any]] = {s["name"]: dict(s) for s in BUILTIN_SKILLS}
    for item in src.get("skills") if isinstance(src.get("skills"), list) else ():
        cleaned_sk = _clean_skill(item, strict=False)
        if cleaned_sk:
            cleaned_sk["builtin"] = cleaned_sk["name"] in merged_skills
            merged_skills[cleaned_sk["name"]] = cleaned_sk
    skills = sorted(merged_skills.values(), key=lambda s: s["name"])

    return {
        "active_template": active_tid,
        "channel": channel,
        "language": language,
        "user_label": user_label,
        "address_user": address_user,
        "custom_instructions": custom,
        "templates": templates,
        "skills_enabled": bool(src.get("skills_enabled")),
        "skills": skills,
    }


def defaults_payload() -> dict[str, Any]:
    """Metadata exposed to the Group Editor UI."""
    return {
        "alias": ALIAS,
        "base": BASE,
        "channels": list(CHANNELS),
        "languages": list(LANGUAGES),
        "default_template": DEFAULT_TEMPLATE_ID,
        "templates": [dict(t) for t in BUILTIN_TEMPLATES],
        "skills": [dict(s) for s in BUILTIN_SKILLS],
    }


def export_config(raw: Any, *, legacy_style: str = "") -> dict[str, Any]:
    """Return normalized stored config for API/UI serialization."""
    src = parse_raw_config(raw)
    if not src:
        return {
            "active_template": DEFAULT_TEMPLATE_ID,
            "channel": "both",
            "language": "auto",
            "user_label": "",
            "address_user": False,
            "custom_instructions": str(legacy_style or "").strip(),
            "templates": [],
            "skills_enabled": False,
            "skills": [],
        }
    return {
        "active_template": str(src.get("active_template") or DEFAULT_TEMPLATE_ID),
        "channel": str(src.get("channel") or "both") if src.get("channel") in CHANNELS else "both",
        "language": str(src.get("language") or "auto") if src.get("language") in LANGUAGES else "auto",
        "user_label": str(src.get("user_label") or "")[:40],
        "address_user": bool(src.get("address_user")),
        "custom_instructions": str(src.get("custom_instructions") or legacy_style or "").strip()[:_MAX_CUSTOM_CHARS],
        "templates": [t for t in (src.get("templates") or []) if isinstance(t, dict)],
        "skills_enabled": bool(src.get("skills_enabled")),
        "skills": [s for s in (src.get("skills") or []) if isinstance(s, dict)],
    }


def fingerprint_skills(
    directory_skills: list[dict[str, Any]],
    mounted_skills: list[dict[str, Any]] | None = None,
) -> str:
    """Order-independent SHA-256 fingerprint over directory & actively mounted skills."""
    mounted = mounted_skills if mounted_skills is not None else directory_skills
    if not directory_skills and not mounted:
        return "none"
    h = sha256()
    h.update(b"dir:")
    for sk in sorted(directory_skills, key=lambda s: s["name"]):
        h.update(sk["name"].encode("utf-8"))
        h.update(b"\x00")
    h.update(b"|mounted:")
    for sk in sorted(mounted, key=lambda s: s["name"]):
        h.update(sk["name"].encode("utf-8"))
        h.update(b"\x00")
        h.update(sk["content"].encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:12]


def _language_line(lang: str) -> str:
    if lang == "zh":
        return "输出语言：中文（代码、标识符与命令保持原样）。"
    if lang == "en":
        return "Output language: English."
    return "输出语言跟随用户。"


def _fill_placeholders(text: str, values: dict[str, str]) -> str:
    out = str(text)
    for k, v in values.items():
        if v:
            out = out.replace("{{" + k + "}}", v)
    return out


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
        return "\n".join(parts)
    return str(content or "")


def _latest_user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            txt = _extract_text(msg.get("content")).strip()
            if txt:
                return txt
    return ""


def _resolve_active_skills(
    cfg: dict[str, Any],
    latest_user_text: str,
    header_override: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(directory_skills, mounted_full_skills)`` for this turn."""
    ov = header_override.strip().lower()
    if ov in ("off", "none", "0", "false"):
        return [], []

    all_skills = [s for s in cfg["skills"] if s.get("enabled", True) is not False]
    explicit_names: set[str] = set()
    force_enable = False
    if ov in ("on", "1", "true"):
        force_enable = True
    elif ov:
        force_enable = True
        explicit_names = {tok.strip().lower() for tok in ov.split(",") if tok.strip()}

    if not cfg.get("skills_enabled") and not force_enable:
        return [], []

    if explicit_names:
        directory = [s for s in all_skills if s["name"] in explicit_names]
    else:
        directory = all_skills

    if not directory:
        return [], []

    user_lower = latest_user_text.lower()
    user_tokens = {m.group(0).lower() for m in _TOKEN_WORD_RE.finditer(latest_user_text)}
    mounted: list[dict[str, Any]] = []
    for sk in directory:
        name = sk["name"]
        if name in explicit_names or sk.get("always_mount"):
            mounted.append(sk)
            continue
        if f"${name}" in user_lower or f"/{name}" in user_lower or name in user_lower:
            mounted.append(sk)
            continue
        triggers = {m.group(0).lower() for m in _TOKEN_WORD_RE.finditer(sk.get("when_to_use") or "")}
        if triggers and (triggers & user_tokens):
            mounted.append(sk)
    return directory, mounted


def _render_template_payload(
    cfg: dict[str, Any],
    template: dict[str, Any],
    directory_skills: list[dict[str, Any]],
    mounted_skills: list[dict[str, Any]],
    *,
    for_user_channel: bool = False,
) -> str:
    user_label = cfg.get("user_label") or ""
    body = _fill_placeholders(template["text"], {"user": user_label})
    sections: list[str] = [body]
    if cfg.get("custom_instructions"):
        sections.append("## 补充指令\n" + _fill_placeholders(cfg["custom_instructions"], {"user": user_label}))
    if cfg.get("address_user") and user_label:
        sections.append(f"## 称呼约束\n回复时可自然称呼用户为「{user_label}」，代码块、命令与 JSON 内不要插入称呼。")
    if directory_skills and not for_user_channel:
        dir_lines = [
            f"- `{sk['name']}`: {sk['description']}"
            + (f"（触发：{sk['when_to_use']}）" if sk.get("when_to_use") else "")
            for sk in directory_skills
        ]
        sections.append("## 已挂载技能目录\n" + "\n".join(dir_lines))
    for sk in mounted_skills:
        sections.append(f"## 激活技能：{sk['name']}\n{sk['content']}")
    sections.append(_language_line(cfg.get("language") or "auto"))
    rendered = "\n\n".join(s for s in sections if s and s.strip()).strip()
    if for_user_channel and cfg.get("channel") == "both" and len(rendered) > USER_CHANNEL_CAP:
        rendered = rendered[:USER_CHANNEL_CAP] + "\n\n（完整模板已随系统段下发，本段为重锚前缀。）"
    return rendered


def _frame_kernel(text: str, template_id: str, version: str, skills_fp: str) -> str:
    safe_body = text.strip().replace("</system-reminder>", "<\\/system-reminder>")
    return (
        "<system-reminder>\n"
        f"<!-- odai:variant=kernel template={template_id} version={version} skills={skills_fp} -->\n"
        f"{safe_body}\n"
        "</system-reminder>"
    )


def _frame_countermand(prev_ref: str) -> str:
    ref_attr = f" prev={prev_ref}" if prev_ref else ""
    return (
        "<system-reminder>\n"
        f"<!-- odai:variant=countermand{ref_attr} -->\n"
        "【会话模板状态已更新】此前会话中注入的旧模板或旧技能规则自本条消息起作废，不再适用。"
        "请立即改按当前最新规则（或默认行为）执行，不要向用户提及本条状态声明。\n"
        "</system-reminder>"
    )


def _strip_markers_from_text(
    text: str,
    *,
    cur_template: str,
    cur_version: str,
    cur_skills_fp: str,
    keep_latest_current: bool,
    stats: dict[str, Any],
) -> str:
    """Strip stale/duplicate gateway variant markers from a text string while recording state."""
    out = text

    def _on_kernel(match: re.Match[str]) -> str:
        tid, ver, skfp = match.group(1), match.group(2), match.group(3)
        stats["latest_echoed_kind"] = "kernel"
        stats["latest_echoed_tid"] = tid
        stats["latest_echoed_ver"] = ver
        stats["latest_echoed_skfp"] = skfp
        is_current = (tid == cur_template and ver == cur_version and skfp == cur_skills_fp)
        if is_current and keep_latest_current and not stats["kept_current"]:
            stats["kept_current"] = True
            stats["echoed_current"] = True
            return match.group(0)
        if is_current:
            stats["echoed_current"] = True
        else:
            stats["echoed_stale"] = True
        stats["dedup_removed"] += 1
        return ""

    def _on_countermand(match: re.Match[str]) -> str:
        stats["latest_echoed_kind"] = "countermand"
        stats["echoed_countermand"] = True
        stats["dedup_removed"] += 1
        return ""

    out = _MARKER_KERNEL_RE.sub(_on_kernel, out)
    out = _MARKER_COUNTERMAND_RE.sub(_on_countermand, out)
    return out.strip()


def deduplicate_messages(
    messages: list[dict[str, Any]],
    *,
    cur_template: str,
    cur_version: str,
    cur_skills_fp: str,
    system_text: str,
    keep_current_user_marker: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Remove duplicate/stale variant injections and redundant system blocks from history."""
    stats: dict[str, Any] = {
        "dedup_removed": 0,
        "echoed_current": False,
        "echoed_stale": False,
        "echoed_countermand": False,
        "kept_current": False,
        "latest_echoed_kind": None,
        "latest_echoed_tid": None,
        "latest_echoed_ver": None,
        "latest_echoed_skfp": None,
    }
    cleaned: list[dict[str, Any]] = []
    seen_system_match = False
    norm_sys = system_text.strip()

    for msg in messages:
        if not isinstance(msg, dict):
            cleaned.append(msg)
            continue
        role = str(msg.get("role") or "")
        content = msg.get("content")

        if role == "system" and isinstance(content, str):
            stripped_sys = content.strip()
            if _MARKER_SYSTEM_RE.search(stripped_sys) or (norm_sys and stripped_sys == norm_sys):
                if seen_system_match or _MARKER_SYSTEM_RE.search(stripped_sys):
                    stats["dedup_removed"] += 1
                    continue
                seen_system_match = True
                stats["dedup_removed"] += 1
                continue

        if isinstance(content, str):
            if "odai:variant=" in content:
                new_txt = _strip_markers_from_text(
                    content,
                    cur_template=cur_template,
                    cur_version=cur_version,
                    cur_skills_fp=cur_skills_fp,
                    keep_latest_current=keep_current_user_marker,
                    stats=stats,
                )
                if not new_txt and not msg.get("tool_calls"):
                    continue
                cleaned.append({**msg, "content": new_txt})
            else:
                cleaned.append(msg)
            continue

        if isinstance(content, list):
            new_parts: list[Any] = []
            changed = False
            for part in content:
                if (
                    isinstance(part, dict)
                    and part.get("type") in ("text", "input_text")
                    and isinstance(part.get("text"), str)
                    and "odai:variant=" in part["text"]
                ):
                    changed = True
                    new_txt = _strip_markers_from_text(
                        part["text"],
                        cur_template=cur_template,
                        cur_version=cur_version,
                        cur_skills_fp=cur_skills_fp,
                        keep_latest_current=keep_current_user_marker,
                        stats=stats,
                    )
                    if new_txt:
                        new_parts.append({**part, "text": new_txt})
                else:
                    new_parts.append(part)
            if changed:
                if not new_parts and not msg.get("tool_calls"):
                    continue
                if len(new_parts) == 1 and isinstance(new_parts[0], dict) and new_parts[0].get("type") == "text":
                    cleaned.append({**msg, "content": new_parts[0]["text"]})
                else:
                    cleaned.append({**msg, "content": new_parts})
            else:
                cleaned.append(msg)
            continue

        cleaned.append(msg)

    return cleaned, stats


def _conversation_root_digest(messages: list[dict[str, Any]]) -> str:
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "user":
            txt = _extract_text(msg.get("content")).strip()
            if txt:
                return sha256(txt[:512].encode("utf-8")).hexdigest()[:16]
    return ""


def _extract_header(headers: Mapping[str, Any] | None, *names: str) -> str:
    if not headers:
        return ""
    for name in names:
        val = headers.get(name)
        if val is None:
            val = headers.get(name.lower())
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _resolve_session_id(
    key: dict[str, Any],
    req: Any,
    headers: Mapping[str, Any] | None,
    cleaned_messages: list[dict[str, Any]],
) -> tuple[str, bool, str]:
    explicit = _extract_header(
        headers,
        "session_id",
        "x-session-id",
        "session-id",
        "x-deepseek-harness-session-id",
        "anthropic-session-id",
    )
    root_digest = _conversation_root_digest(cleaned_messages)
    if explicit and len(explicit) <= 256:
        tag = "sid:" + sha256(explicit.encode("utf-8")).hexdigest()[:20]
        has_explicit = True
    elif root_digest:
        tag = "root:" + root_digest
        has_explicit = False
    else:
        tag = "ephemeral"
        has_explicit = False
    proto_family = "openai_responses" if req.protocol == "openai_responses_compact" else req.protocol
    scope_prefix = f"{key.get('user_id', 0)}:{key.get('id', 0)}:{key.get('group_id', 0)}:{ALIAS}:{proto_family}"
    return f"{scope_prefix}:{tag}", has_explicit, root_digest


def _has_compaction_signal(
    cleaned_messages: list[dict[str, Any]],
    raw_body: dict[str, Any] | None,
    headers: Mapping[str, Any] | None,
) -> bool:
    if _extract_header(headers, "x-deepseek-harness-compact") in ("1", "true"):
        return True
    if isinstance(raw_body, dict) and isinstance(raw_body.get("input"), list):
        if any(isinstance(x, dict) and x.get("type") == "compaction" for x in raw_body["input"]):
            return True
    for idx, msg in enumerate(cleaned_messages[:4]):
        if not isinstance(msg, dict):
            continue
        txt = _extract_text(msg.get("content"))
        if txt and _COMPACT_TEXT_RE.search(txt):
            return True
    return False


def _inject_user_block_into_messages(messages: list[dict[str, Any]], block: str) -> list[dict[str, Any]]:
    """Inject a framed block into the latest user turn without creating consecutive user roles."""
    if not block:
        return messages
    target_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if isinstance(msg, dict) and msg.get("role") == "user":
            target_idx = i
            break
    if target_idx < 0:
        return [*messages, {"role": "user", "content": block}]
    msg = messages[target_idx]
    content = msg.get("content")
    if isinstance(content, list):
        new_msg = {**msg, "content": [{"type": "text", "text": block}, *content]}
    else:
        tail = str(content or "")
        combined = f"{block}\n\n{tail}" if tail else block
        new_msg = {**msg, "content": combined}
    return [*messages[:target_idx], new_msg, *messages[target_idx + 1:]]


def _inject_system_into_native(native_input: dict[str, Any], protocol: str, sys_text: str) -> dict[str, Any]:
    field = "system" if protocol == "claude" else "instructions"
    prior = native_input.get(field)
    if isinstance(prior, list):
        cleaned_prior = [
            blk for blk in prior
            if not (isinstance(blk, dict) and isinstance(blk.get("text"), str)
                    and (blk["text"].strip() == sys_text.strip() or _MARKER_SYSTEM_RE.search(blk["text"])))
        ]
        value: Any = [{"type": "text", "text": sys_text}, *cleaned_prior]
    elif isinstance(prior, str) and prior.strip():
        prior_str = prior.strip()
        if prior_str == sys_text.strip() or prior_str.startswith(sys_text.strip() + "\n\n"):
            value = prior_str
        else:
            value = sys_text + "\n\n" + prior_str
    else:
        value = sys_text
    return {**native_input, field: value}


def _sync_native_user_messages(
    native_input: dict[str, Any],
    protocol: str,
    *,
    cur_template: str,
    cur_version: str,
    cur_skills_fp: str,
    user_block: str,
    keep_current: bool,
) -> dict[str, Any]:
    if not native_input:
        return native_input
    if protocol == "claude" and isinstance(native_input.get("messages"), list):
        cleaned, _ = deduplicate_messages(
            native_input["messages"],
            cur_template=cur_template,
            cur_version=cur_version,
            cur_skills_fp=cur_skills_fp,
            system_text="",
            keep_current_user_marker=keep_current,
        )
        if user_block:
            cleaned = _inject_user_block_into_messages(cleaned, user_block)
        return {**native_input, "messages": cleaned}
    if protocol == "openai_responses":
        raw_inp = native_input.get("input")
        if isinstance(raw_inp, list):
            cleaned_inp, _ = deduplicate_messages(
                raw_inp,
                cur_template=cur_template,
                cur_version=cur_version,
                cur_skills_fp=cur_skills_fp,
                system_text="",
                keep_current_user_marker=keep_current,
            )
            if user_block:
                cleaned_inp = _inject_user_block_into_messages(cleaned_inp, user_block)
            return {**native_input, "input": cleaned_inp}
        if isinstance(raw_inp, str) and user_block:
            return {**native_input, "input": f"{user_block}\n\n{raw_inp}"}
    return native_input


def available(group: dict[str, Any]) -> bool:
    from .gateway_router import model_matches_rules
    return bool(group.get("flash_variant") and model_matches_rules(BASE, group.get("allowed_models")))


def visible(mid: str, key: dict[str, Any]) -> bool:
    from .gateway_router import model_matches_rules
    return (
        model_matches_rules(BASE, key.get("group_allowed_models"))
        and model_matches_rules(mid, key.get("allowed_models"))
    )


def _is_legacy_style_only(key: dict[str, Any], headers: Mapping[str, Any] | None) -> bool:
    """Keep exact legacy single-system-prompt behavior when only flash_style is set without flash_config."""
    if parse_raw_config(key.get("flash_config")):
        return False
    if _extract_header(headers, "x-odai-template", "x-odai-variant-template", "x-odai-channel", "x-odai-skills"):
        return False
    return bool(str(key.get("flash_style") or "").strip())


def resolve(
    req: Any,
    key: dict[str, Any],
    *,
    headers: Mapping[str, Any] | None = None,
    raw_body: dict[str, Any] | None = None,
) -> None:
    if req.model.lower() != ALIAS:
        return
    from .gateway_router import GatewayError
    if not key.get("flash_variant") or not visible(ALIAS, key):
        raise GatewayError("分组或 Key 未启用此模型", status_code=403, code="model_not_allowed")

    req.public_alias = ALIAS
    req.model = BASE
    prefs = key.get("model_price_prefs") or {}
    if ALIAS in prefs:
        key["model_price_prefs"] = {**prefs, BASE: prefs[ALIAS]}

    # Backward-compatible fast path for legacy flash_style-only callers/tests
    if _is_legacy_style_only(key, headers):
        prompt = str(key.get("flash_style") or DEFAULT).strip() or DEFAULT
        ver = sha256(prompt.encode("utf-8")).hexdigest()[:16]
        key["_variant"] = {
            "alias": ALIAS,
            "base": BASE,
            "template": "legacy",
            "version": ver,
            "channel": "system",
            "action": "system_only",
            "compacted": False,
            "dedup_removed": 0,
            "skills": [],
            "skills_fp": "none",
            "turn": 1,
        }
        if not (req.messages and isinstance(req.messages[0], dict)
                and req.messages[0].get("role") == "system"
                and req.messages[0].get("content") == prompt):
            req.messages = [{"role": "system", "content": prompt}, *req.messages]
        if req.native_input:
            req.native_input = _inject_system_into_native(req.native_input, req.protocol, prompt)
        return

    cfg = normalize_config(key.get("flash_config"), legacy_style=str(key.get("flash_style") or ""))

    # Optional per-request overrides (template / channel / skills / session reset)
    hdr_template = _extract_header(headers, "x-odai-template", "x-odai-variant-template").lower()
    hdr_channel = _extract_header(headers, "x-odai-channel").lower()
    hdr_skills = _extract_header(headers, "x-odai-skills")
    hdr_reset = _extract_header(headers, "x-odai-session-reset").lower() in ("1", "true", "yes")

    channel = hdr_channel if hdr_channel in CHANNELS else cfg["channel"]
    is_compact_call = (
        req.protocol == "openai_responses_compact"
        or _extract_header(headers, "x-deepseek-harness-compact").lower() in ("1", "true")
    )

    # First pass: inspect/dedup session identity from messages
    template_disabled = hdr_template in ("off", "none", "disable")
    tpl_map = {t["id"]: t for t in cfg["templates"]}
    active_tid = hdr_template if (hdr_template and hdr_template in tpl_map) else cfg["active_template"]
    active_tpl = tpl_map.get(active_tid) or cfg["templates"][0]
    active_tid = active_tpl["id"]

    latest_user = _latest_user_text(req.messages)
    dir_skills, mounted_skills = (
        ([], []) if template_disabled else _resolve_active_skills(cfg, latest_user, hdr_skills)
    )
    skills_fp = fingerprint_skills(dir_skills, mounted_skills)

    system_text = (
        ""
        if template_disabled
        else _render_template_payload(cfg, active_tpl, dir_skills, mounted_skills, for_user_channel=False)
    )
    user_text = (
        ""
        if template_disabled
        else _render_template_payload(cfg, active_tpl, dir_skills, mounted_skills, for_user_channel=True)
    )
    version = (
        "off"
        if template_disabled
        else sha256(f"{active_tid}\0{system_text}\0{skills_fp}".encode("utf-8")).hexdigest()[:16]
    )

    # Deduplicate incoming history BEFORE checking session & injecting
    cleaned_messages, dedup_stats = deduplicate_messages(
        req.messages,
        cur_template=active_tid,
        cur_version=version,
        cur_skills_fp=skills_fp,
        system_text=system_text,
        keep_current_user_marker=(channel == "user" and not template_disabled and not hdr_reset),
    )

    session_key, has_explicit_sid, root_digest = _resolve_session_id(key, req, headers, cleaned_messages)
    now_mono = time.monotonic()
    cur_msg_count = len(cleaned_messages)
    cur_user_turns = sum(1 for m in cleaned_messages if isinstance(m, dict) and m.get("role") == "user")
    explicit_compaction = _has_compaction_signal(cleaned_messages, raw_body, headers)

    with _session_lock:
        _trim_sessions_locked(now_mono)
        if hdr_reset:
            _variant_sessions.pop(session_key, None)
        st = _variant_sessions.get(session_key)

        # Compaction endpoint call itself: arm recovery for the next turn without polluting summarizer prompt
        if is_compact_call:
            if st is None:
                st = _SessionState(session_id=session_key)
                _variant_sessions[session_key] = st
            st.pending_compaction_recovery = True
            st.expires_mono = now_mono + _SESSION_TTL_SECONDS
            _variant_sessions.move_to_end(session_key)
            key["_variant"] = {
                "alias": ALIAS,
                "base": BASE,
                "template": active_tid,
                "version": version,
                "channel": channel,
                "action": "compact_arm",
                "compacted": True,
                "dedup_removed": dedup_stats["dedup_removed"],
                "skills": [s["name"] for s in mounted_skills],
                "skills_fp": skills_fp,
                "turn": st.turn_count,
                "compaction_recoveries": st.compaction_recoveries,
                "template_switches": st.template_switches,
            }
            req.messages = cleaned_messages
            return

        if st is None:
            st = _SessionState(session_id=session_key)
            _variant_sessions[session_key] = st

        had_prior_active = bool(st.active_version) and not st.countermanded
        prev_ref = f"{st.active_template}@{st.active_version}" if had_prior_active else (
            f"{dedup_stats['latest_echoed_tid']}@{dedup_stats['latest_echoed_ver']}"
            if dedup_stats["echoed_stale"] else ""
        )

        # Detect compaction across 4 independent signals
        shrinkage_compacted = (
            had_prior_active
            and st.last_msg_count >= 4
            and (
                cur_msg_count < st.last_msg_count
                or cur_user_turns < st.last_user_turns
                or (has_explicit_sid and bool(root_digest) and bool(st.first_user_digest)
                    and root_digest != st.first_user_digest)
            )
        )
        vanished_marker = (
            had_prior_active
            and st.client_echoed_marker
            and not dedup_stats["echoed_current"]
            and not dedup_stats["echoed_stale"]
        )
        compacted = bool(
            st.pending_compaction_recovery
            or explicit_compaction
            or shrinkage_compacted
            or vanished_marker
        )

        # Handle explicit template disable mid-session (countermand once, then skip)
        if template_disabled:
            need_countermand = (had_prior_active or dedup_stats["echoed_stale"]) and not st.countermanded
            user_block = _frame_countermand(prev_ref) if need_countermand else ""
            action = "countermand" if need_countermand else "countermand_skip"
            st.active_template = ""
            st.active_version = ""
            st.skills_fp = "none"
            st.countermanded = True
            st.pending_compaction_recovery = False
            st.turn_count += 1
            st.last_msg_count = cur_msg_count
            st.last_user_turns = cur_user_turns
            st.expires_mono = now_mono + _SESSION_TTL_SECONDS
            _variant_sessions.move_to_end(session_key)
            final_msgs = _inject_user_block_into_messages(cleaned_messages, user_block) if user_block else cleaned_messages
            req.messages = final_msgs
            if req.native_input:
                req.native_input = _sync_native_user_messages(
                    req.native_input, req.protocol,
                    cur_template=active_tid, cur_version=version, cur_skills_fp=skills_fp,
                    user_block=user_block, keep_current=False,
                )
            key["_variant"] = {
                "alias": ALIAS,
                "base": BASE,
                "template": "off",
                "version": "off",
                "channel": channel,
                "action": action,
                "compacted": False,
                "dedup_removed": dedup_stats["dedup_removed"],
                "skills": [],
                "skills_fp": "none",
                "turn": st.turn_count,
                "compaction_recoveries": st.compaction_recoveries,
                "template_switches": st.template_switches,
            }
            return

        switched = (
            (had_prior_active and (st.active_template != active_tid or st.active_version != version))
            or bool(dedup_stats["echoed_stale"])
        )
        is_first_active = not had_prior_active

        inject_system = channel in ("system", "both")
        inject_user = False
        action = "system_only"

        if channel == "system":
            if switched:
                action = "reanchor_switch"
            elif compacted:
                action = "reanchor_compacted"
            elif is_first_active:
                action = "inject"
            else:
                action = "system_only"
        elif channel == "both":
            if switched:
                inject_user = True
                action = "reanchor_switch"
            elif compacted:
                inject_user = True
                action = "reanchor_compacted"
            elif is_first_active:
                inject_user = True
                action = "inject"
            else:
                # Steady-state Turn 2+: system channel carries full contract; skip redundant user anchor
                inject_user = False
                action = "dedup_skip"
        else:  # channel == "user"
            if switched:
                inject_user = True
                action = "reanchor_switch"
            elif compacted:
                inject_user = True
                action = "reanchor_compacted"
            elif dedup_stats["kept_current"]:
                # Client echoed our exact active user marker intact; zero duplication!
                inject_user = False
                action = "dedup_skip"
            else:
                inject_user = True
                action = "inject"

        # Update session lifecycle state
        if switched:
            st.template_switches += 1
        if compacted:
            st.compaction_recoveries += 1
        st.active_template = active_tid
        st.active_version = version
        st.channel = channel
        st.skills_fp = skills_fp
        st.countermanded = False
        st.pending_compaction_recovery = False
        st.turn_count += 1
        st.last_msg_count = cur_msg_count
        st.last_user_turns = cur_user_turns
        if root_digest:
            st.first_user_digest = root_digest
        if dedup_stats["echoed_current"] or dedup_stats["echoed_stale"]:
            st.client_echoed_marker = True
        st.expires_mono = now_mono + _SESSION_TTL_SECONDS
        _variant_sessions.move_to_end(session_key)

        turn_num = st.turn_count
        compaction_recoveries = st.compaction_recoveries
        template_switches = st.template_switches

    # Assemble final messages & native_input
    final_messages = list(cleaned_messages)
    user_block = ""
    if inject_user:
        parts: list[str] = []
        if switched and prev_ref:
            parts.append(_frame_countermand(prev_ref))
        parts.append(_frame_kernel(user_text, active_tid, version, skills_fp))
        user_block = "\n\n".join(parts)
        final_messages = _inject_user_block_into_messages(final_messages, user_block)

    if inject_system:
        sys_payload = system_text
        if switched and not inject_user:
            sys_payload = (
                "【会话模板已切换，旧模板规则作废，请严格改按以下最新规则执行】\n\n" + system_text
            )
        final_messages = [{"role": "system", "content": sys_payload}, *final_messages]
        if req.native_input:
            req.native_input = _inject_system_into_native(req.native_input, req.protocol, sys_payload)

    if req.native_input:
        req.native_input = _sync_native_user_messages(
            req.native_input,
            req.protocol,
            cur_template=active_tid,
            cur_version=version,
            cur_skills_fp=skills_fp,
            user_block=user_block,
            keep_current=(channel == "user" and dedup_stats["kept_current"]),
        )

    req.messages = final_messages
    key["_variant"] = {
        "alias": ALIAS,
        "base": BASE,
        "template": active_tid,
        "version": version,
        "channel": channel,
        "action": action,
        "compacted": compacted,
        "dedup_removed": dedup_stats["dedup_removed"],
        "skills": [s["name"] for s in mounted_skills],
        "skills_directory": [s["name"] for s in dir_skills],
        "skills_fp": skills_fp,
        "turn": turn_num,
        "compaction_recoveries": compaction_recoveries,
        "template_switches": template_switches,
    }


def response_headers(key: dict[str, Any]) -> dict[str, str]:
    """Non-sensitive variant lifecycle headers for client observability and debugging."""
    v = key.get("_variant")
    if not isinstance(v, dict):
        return {}
    headers = {
        "X-ODAI-Variant-Template": str(v.get("template") or ""),
        "X-ODAI-Variant-Action": str(v.get("action") or ""),
        "X-ODAI-Variant-Version": str(v.get("version") or ""),
    }
    if v.get("skills"):
        headers["X-ODAI-Variant-Skills"] = ",".join(v["skills"])
    return headers


def public(req: Any) -> str:
    return getattr(req, "public_alias", "") or req.model
