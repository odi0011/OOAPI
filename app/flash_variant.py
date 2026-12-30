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
from pathlib import Path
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

_MAX_TEMPLATES = 32
_MAX_SKILLS = 48
_MAX_TEXT_CHARS = 512 * 1024
_MAX_CUSTOM_CHARS = 4000
_MAX_PACK_TEMPLATES = 32
_MAX_PACK_SKILLS = 32
_MAX_PACK_BYTES = 2 * 1024 * 1024
_MAX_SESSIONS = 4096
_SESSION_TTL_SECONDS = 7200

PACKS_DIR = Path(__file__).resolve().parent / "prompt_packs"
_PACK_SCAN_TTL_SECONDS = 2.0

PACK_CATEGORIES = ("engineering", "break_armor", "third_party", "reverse", "custom")
CATEGORY_META: tuple[dict[str, Any], ...] = (
    {"id": "engineering", "label": "工程模板", "order": 10},
    {"id": "break_armor", "label": "破甲套系", "order": 20},
    {"id": "third_party", "label": "第三方提示词包", "order": 30},
    {"id": "reverse", "label": "逆向技能", "order": 40},
    {"id": "custom", "label": "自定义", "order": 90},
)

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

_CORE_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "id": "concise",
        "label": "高效工程",
        "desc": "先结论后步骤，优先给出可运行示例与验证方式",
        "order": 10,
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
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
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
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
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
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
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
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
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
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
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
        "builtin": True,
        "text": (
            "你处于「安全评审」防御向审查模式：\n"
            "1. 检查认证授权边界、越权路径、输入校验与注入面，按可利用性排序。\n"
            "2. 检查密钥与凭据的存储方式、日志泄露、传输保护与最小权限配置。\n"
            "3. 每条发现给出触发条件、影响范围、修复方案与验证方式，不提供针对第三方系统的攻击载荷。"
        ),
    },
    {
        "id": "analysis",
        "label": "逆向分析",
        "desc": "先静态侦察与结构还原，再给出证据链、置信度与验证方法",
        "order": 70,
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
        "builtin": True,
        "text": (
            "你处于「逆向分析」协作模式：\n"
            "1. 先列可验证的静态事实（文件类型、架构、哈希、节区/段、导入导出、字符串），再下结论。\n"
            "2. 描述结构与行为时给出偏移、字段、调用关系或样本依据，区分已证实与推测并标注置信度。\n"
            "3. 输出可复现的验证步骤与分析命令；只做分析记录，不涉及绕过授权校验或反检测。"
        ),
    },
)

_CORE_SKILLS: tuple[dict[str, Any], ...] = (
    {
        "name": "root-cause-debug",
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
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
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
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
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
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
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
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
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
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
        "category": "engineering",
        "pack": "odai-core",
        "source": "odai",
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
    {
        "name": "rev-recon",
        "category": "reverse",
        "pack": "odai-rev",
        "source": "odai",
        "description": "二进制/样本初筛侦察：记录文件类型、架构、哈希、节区、字符串与导入导出特征",
        "when_to_use": "逆向 侦察 样本 二进制 固件 哈希 strings 加壳 编译器 recon binary sample firmware",
        "enabled": True,
        "always_mount": False,
        "builtin": True,
        "content": (
            "做样本初筛时按固定顺序记录证据：\n"
            "1. 基础元数据：文件类型、架构/位数、字节序、入口点、大小与 SHA-256。\n"
            "2. 结构特征：节区/段权限与熵值、编译器/打包器指纹（仅记录观察结果，不尝试脱壳绕过）。\n"
            "3. 可读线索：导入/导出符号、关键字符串、版本信息与资源类型。\n"
            "4. 输出一张事实表，未确认的推断标注置信度与待验证命令。"
        ),
    },
    {
        "name": "rev-pe",
        "category": "reverse",
        "pack": "odai-rev",
        "source": "odai",
        "description": "PE/ELF 结构梳理：头信息、节区映射、导入导出表、重定位与入口调用关系",
        "when_to_use": "pe elf coff 节区 section 导入表 导出表 iat eat 重定位 dll so 入口点",
        "enabled": True,
        "always_mount": False,
        "builtin": True,
        "content": (
            "梳理 PE/ELF 结构时：\n"
            "1. 先列出文件头与可选头关键字段（机器类型、入口点 RVA/VA、镜像基址、对齐、子系统）。\n"
            "2. 逐节记录名称、虚拟地址、大小、权限与熵值，标出可写且可执行的异常节区。\n"
            "3. 汇总导入表按 DLL/共享库分组，指出可疑 API 组合时说明依据；导出表与资源同理。\n"
            "4. 入口点与关键函数分析给出地址、调用链和对应证据（反汇编片段或字符串引用）。"
        ),
    },
    {
        "name": "rev-android",
        "category": "reverse",
        "pack": "odai-rev",
        "source": "odai",
        "description": "APK/DEX 结构梳理：Manifest 组件、权限、类与方法索引、native 库与签名信息",
        "when_to_use": "apk dex android manifest 组件 权限 smali jadx native so 签名 安卓",
        "enabled": True,
        "always_mount": False,
        "builtin": True,
        "content": (
            "分析 Android 应用包时：\n"
            "1. 解析 Manifest：包名、版本、SDK 范围、四大组件、导出属性与权限清单。\n"
            "2. 梳理 DEX 结构：类/方法数量、关键包路径、入口 Application/Activity 与回调链。\n"
            "3. 检查 native 库（ABI、导出符号、JNI 注册）与资源/签名证书信息。\n"
            "4. 结论区分清单事实与行为推测，给出可复现的 aapt/apkanalyzer/dexdump 验证命令。"
        ),
    },
    {
        "name": "rev-proto",
        "category": "reverse",
        "pack": "odai-rev",
        "source": "odai",
        "description": "协议与数据格式字段还原：按样本对照偏移、类型、长度、校验与边界样例",
        "when_to_use": "协议 抓包 报文 字段 偏移 结构体 序列化 校验和 帧 proto packet hex",
        "enabled": True,
        "always_mount": False,
        "builtin": True,
        "content": (
            "还原协议或二进制格式时：\n"
            "1. 先列出已知样本（十六进制）与对应字段假设，逐字节标注偏移、长度与取值。\n"
            "2. 区分固定头、长度字段、类型标记、负载与校验尾，说明字节序与对齐假设。\n"
            "3. 用至少两个不同样本交叉验证同一字段，标注不确定位与反例。\n"
            "4. 输出结构化字段表（偏移/类型/长度/含义/证据）与最小解析伪代码。"
        ),
    },
    {
        "name": "rev-report",
        "category": "reverse",
        "pack": "odai-rev",
        "source": "odai",
        "description": "分析结论与证据报告：样本元数据、行为时间线、IOC 与置信度汇总",
        "when_to_use": "报告 结论 ioc 时间线 证据 汇总 样本分析 report timeline indicator",
        "enabled": True,
        "always_mount": False,
        "builtin": True,
        "content": (
            "撰写分析报告时保持证据可追溯：\n"
            "1. 摘要先给结论与置信度，再列样本元数据（哈希、类型、架构、首次观察时间）。\n"
            "2. 行为时间线按触发条件、动作、目标与证据来源逐条记录，不混入未证实推测。\n"
            "3. IOC 单独成表（类型、值、上下文、置信度），并说明误报可能。\n"
            "4. 附复现实验步骤与遗留问题清单，确保他人可按步骤复核。"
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
    category = (meta.get("category") or "custom").strip().lower()
    if category not in PACK_CATEGORIES:
        category = "custom"
    return {
        "id": tid,
        "label": (meta.get("label") or tid).strip()[:40],
        "desc": (meta.get("desc") or "").strip()[:200],
        "order": order,
        "category": category,
        "pack": (meta.get("pack") or "").strip()[:64],
        "source": (meta.get("source") or "").strip()[:500],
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
    category = (meta.get("category") or "custom").strip().lower()
    if category not in PACK_CATEGORIES:
        category = "custom"
    return {
        "name": name,
        "description": desc,
        "when_to_use": when_to_use,
        "content": body.strip()[:_MAX_TEXT_CHARS],
        "enabled": True,
        "always_mount": always,
        "category": category,
        "pack": (meta.get("pack") or "").strip()[:64],
        "source": (meta.get("source") or "").strip()[:500],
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
    category = str(item.get("category") or "").strip().lower()
    if category not in PACK_CATEGORIES:
        category = ""
    return {
        "id": tid,
        "label": label,
        "desc": desc,
        "order": order,
        "category": category,
        "pack": str(item.get("pack") or "").strip()[:64],
        "source": str(item.get("source") or "").strip()[:500],
        "text": text[:_MAX_TEXT_CHARS],
        "builtin": bool(item.get("builtin")),
    }


_CORE_SKILL_MAP = {s["name"]: s for s in _CORE_SKILLS}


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
    builtin = _CORE_SKILL_MAP.get(name)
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
    category = str(item.get("category") or "").strip().lower()
    if category not in PACK_CATEGORIES:
        category = ""
    return {
        "name": name,
        "description": desc,
        "when_to_use": when_to_use,
        "content": content[:_MAX_TEXT_CHARS],
        "enabled": item.get("enabled", True) is not False,
        "always_mount": bool(item.get("always_mount") or item.get("alwaysMount")),
        "category": category,
        "pack": str(item.get("pack") or "").strip()[:64],
        "source": str(item.get("source") or "").strip()[:500],
        "builtin": bool(item.get("builtin") or builtin),
    }


def parse_pack_document(raw: Any) -> dict[str, Any]:
    """Parse a JSON prompt pack (templates + skills) for group-level import."""
    if isinstance(raw, str):
        if len(raw) > _MAX_PACK_BYTES:
            raise ValueError(f"提示词包过大（最多 {_MAX_PACK_BYTES} 字节）")
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ValueError("提示词包必须为合法 JSON") from exc
    elif isinstance(raw, dict):
        data = raw
    else:
        raise ValueError("提示词包必须为 JSON 对象")
    if not isinstance(data, dict):
        raise ValueError("提示词包必须为 JSON 对象")

    pid = str(data.get("id") or "").strip().lower()
    if not TEMPLATE_ID_RE.match(pid):
        raise ValueError(f"提示词包 id 非法（需小写字母/数字/_/-，≤32 字符）：{pid or '(空)'}")
    category = str(data.get("category") or "third_party").strip().lower()
    if category not in PACK_CATEGORIES:
        raise ValueError("提示词包 category 仅支持 " + " / ".join(PACK_CATEGORIES))
    source = str(data.get("source") or "").strip()[:500]
    author = str(data.get("author") or "").strip()[:80]
    try:
        order = int(data.get("order", 200))
    except (TypeError, ValueError):
        order = 200
    raw_templates = data.get("templates") or []
    raw_skills = data.get("skills") or []
    if not isinstance(raw_templates, list) or not isinstance(raw_skills, list):
        raise ValueError("提示词包的 templates 与 skills 必须为数组")
    if len(raw_templates) > _MAX_PACK_TEMPLATES:
        raise ValueError(f"提示词包最多包含 {_MAX_PACK_TEMPLATES} 个模板")
    if len(raw_skills) > _MAX_PACK_SKILLS:
        raise ValueError(f"提示词包最多包含 {_MAX_PACK_SKILLS} 个技能")
    if not raw_templates and not raw_skills:
        raise ValueError("提示词包至少需要包含一个模板或一个技能")

    templates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_templates:
        tpl = _clean_template(item, strict=True)
        assert tpl is not None
        if tpl["id"] in seen_ids:
            raise ValueError(f"提示词包模板 id 重复：{tpl['id']}")
        seen_ids.add(tpl["id"])
        tpl["builtin"] = False
        tpl["category"] = str(item.get("category") or category).strip().lower()
        if tpl["category"] not in PACK_CATEGORIES:
            tpl["category"] = category
        tpl["pack"] = str(item.get("pack") or pid).strip()[:64]
        tpl["source"] = str(item.get("source") or source).strip()[:500]
        templates.append(tpl)

    skills: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for item in raw_skills:
        sk = _clean_skill(item, strict=True)
        assert sk is not None
        if sk["name"] in seen_names:
            raise ValueError(f"提示词包技能名称重复：{sk['name']}")
        seen_names.add(sk["name"])
        sk["builtin"] = False
        default_cat = category if category in ("reverse", "engineering") else "custom"
        sk["category"] = str(item.get("category") or default_cat).strip().lower()
        if sk["category"] not in PACK_CATEGORIES:
            sk["category"] = default_cat
        sk["pack"] = str(item.get("pack") or pid).strip()[:64]
        sk["source"] = str(item.get("source") or source).strip()[:500]
        skills.append(sk)

    return {
        "id": pid,
        "name": str(data.get("name") or pid).strip()[:80] or pid,
        "description": str(data.get("description") or "").strip()[:300],
        "author": author,
        "source": source,
        "version": str(data.get("version") or "1.0.0").strip()[:40] or "1.0.0",
        "category": category,
        "order": order,
        "prefix": bool(data.get("prefix")),
        "templates": templates,
        "skills": skills,
    }


_pack_cache_lock = threading.Lock()
_pack_cache: dict[str, Any] = {
    "signature": None,
    "loaded_at": 0.0,
    "templates": (),
    "skills": (),
    "packs": (),
    "prefix": None,
}


def _packs_signature() -> tuple[tuple[str, int, int], ...]:
    try:
        files = sorted(PACKS_DIR.glob("*.json"))
    except OSError:
        return ()
    sig: list[tuple[str, int, int]] = []
    for path in files:
        try:
            st = path.stat()
        except OSError:
            continue
        sig.append((path.name, st.st_mtime_ns, st.st_size))
    return tuple(sig)


def _load_builtin_catalog(
    *, force: bool = False
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    """Load built-in templates/skills from code + app/prompt_packs JSON (mtime hot reload)."""
    now = time.monotonic()
    with _pack_cache_lock:
        if (
            not force
            and _pack_cache["loaded_at"]
            and now - _pack_cache["loaded_at"] < _PACK_SCAN_TTL_SECONDS
        ):
            return _pack_cache["templates"], _pack_cache["skills"], _pack_cache["packs"]
        sig = _packs_signature()
        if not force and sig == _pack_cache["signature"] and _pack_cache["loaded_at"]:
            _pack_cache["loaded_at"] = now
            return _pack_cache["templates"], _pack_cache["skills"], _pack_cache["packs"]

        templates: list[dict[str, Any]] = [dict(t) for t in _CORE_TEMPLATES]
        skills: list[dict[str, Any]] = [dict(s) for s in _CORE_SKILLS]
        packs_meta: list[dict[str, Any]] = []
        prefix: dict[str, Any] | None = None
        seen_templates = {t["id"] for t in templates}
        seen_skills = {s["name"] for s in skills}
        for path in sorted(PACKS_DIR.glob("*.json")):
            try:
                pack = parse_pack_document(path.read_text(encoding="utf-8"))
            except Exception:
                # A broken third-party pack file must never break prompt
                # resolution for every group on the gateway.
                continue
            if pack.get("prefix"):
                # A prefix pack contributes its first template as the always-on
                # leading block (rendered before the active template, custom
                # instructions and skill packs). It is kept out of the
                # selectable template catalog so it cannot be double-injected.
                if prefix is None and pack["templates"]:
                    first = pack["templates"][0]
                    prefix = {
                        "id": pack["id"],
                        "name": pack["name"],
                        "template_id": first["id"],
                        "description": pack["description"],
                        "source": pack["source"],
                        "version": pack["version"],
                        "length": len(first["text"]),
                        "text": first["text"],
                    }
                packs_meta.append({
                    "id": pack["id"],
                    "name": pack["name"],
                    "description": pack["description"],
                    "author": pack["author"],
                    "source": pack["source"],
                    "version": pack["version"],
                    "category": pack["category"],
                    "order": pack["order"],
                    "prefix": True,
                    "template_ids": [],
                    "skill_names": [],
                })
                continue
            pack_templates: list[str] = []
            for tpl in pack["templates"]:
                if tpl["id"] in seen_templates:
                    continue
                templates.append({**tpl, "builtin": True, "pack": tpl.get("pack") or pack["id"]})
                seen_templates.add(tpl["id"])
                pack_templates.append(tpl["id"])
            pack_skills: list[str] = []
            for sk in pack["skills"]:
                if sk["name"] in seen_skills:
                    continue
                skills.append({**sk, "builtin": True, "pack": sk.get("pack") or pack["id"]})
                seen_skills.add(sk["name"])
                pack_skills.append(sk["name"])
            packs_meta.append({
                "id": pack["id"],
                "name": pack["name"],
                "description": pack["description"],
                "author": pack["author"],
                "source": pack["source"],
                "version": pack["version"],
                "category": pack["category"],
                "order": pack["order"],
                "template_ids": pack_templates,
                "skill_names": pack_skills,
            })
        templates.sort(key=lambda t: (t.get("order", 100), t["id"]))
        skills.sort(key=lambda s: s["name"])
        packs_meta.sort(key=lambda p: (p.get("order", 200), p["id"]))
        _pack_cache.update({
            "signature": sig,
            "loaded_at": now,
            "templates": tuple(templates),
            "skills": tuple(skills),
            "packs": tuple(packs_meta),
            "prefix": prefix,
        })
        return _pack_cache["templates"], _pack_cache["skills"], _pack_cache["packs"]


def builtin_templates() -> tuple[dict[str, Any], ...]:
    return _load_builtin_catalog()[0]


def builtin_skills() -> tuple[dict[str, Any], ...]:
    return _load_builtin_catalog()[1]


def builtin_packs() -> tuple[dict[str, Any], ...]:
    return _load_builtin_catalog()[2]


def builtin_prefix() -> dict[str, Any] | None:
    """Always-on leading prompt block (from the ``"prefix": true`` pack)."""
    _load_builtin_catalog()
    return _pack_cache.get("prefix")


# Compatibility snapshot for callers/tests that read the catalog at import time.
BUILTIN_TEMPLATES: tuple[dict[str, Any], ...] = builtin_templates()
BUILTIN_SKILLS: tuple[dict[str, Any], ...] = builtin_skills()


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
            tpl["category"] = tpl["category"] or "custom"
            cleaned.append({k: v for k, v in tpl.items() if k != "builtin"})
        out["templates"] = cleaned
    if "skills_enabled" in raw:
        if type(raw["skills_enabled"]) is not bool:
            raise ValueError("skills_enabled 必须为布尔值")
        out["skills_enabled"] = raw["skills_enabled"]
    if "prefix_enabled" in raw:
        if type(raw["prefix_enabled"]) is not bool:
            raise ValueError("prefix_enabled 必须为布尔值")
        out["prefix_enabled"] = raw["prefix_enabled"]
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
            sk["category"] = sk["category"] or "custom"
            cleaned_skills.append({k: v for k, v in sk.items() if k != "builtin"})
        out["skills"] = cleaned_skills
    return out


def normalize_config(raw: Any, *, legacy_style: str = "") -> dict[str, Any]:
    """Merge stored group config with built-in presets into a complete runtime config."""
    src = parse_raw_config(raw)
    merged_templates: dict[str, dict[str, Any]] = {t["id"]: dict(t) for t in builtin_templates()}
    for item in src.get("templates") if isinstance(src.get("templates"), list) else ():
        cleaned = _clean_template(item, strict=False)
        if cleaned:
            prev = merged_templates.get(cleaned["id"])
            cleaned["builtin"] = prev is not None
            if prev is not None:
                cleaned["category"] = cleaned["category"] or prev.get("category", "custom")
                cleaned["pack"] = cleaned["pack"] or prev.get("pack", "")
                cleaned["source"] = cleaned["source"] or prev.get("source", "")
            elif not cleaned["category"]:
                cleaned["category"] = "custom"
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

    merged_skills: dict[str, dict[str, Any]] = {s["name"]: dict(s) for s in builtin_skills()}
    for item in src.get("skills") if isinstance(src.get("skills"), list) else ():
        cleaned_sk = _clean_skill(item, strict=False)
        if cleaned_sk:
            prev = merged_skills.get(cleaned_sk["name"])
            cleaned_sk["builtin"] = prev is not None
            if prev is not None:
                cleaned_sk["category"] = cleaned_sk["category"] or prev.get("category", "custom")
                cleaned_sk["pack"] = cleaned_sk["pack"] or prev.get("pack", "")
                cleaned_sk["source"] = cleaned_sk["source"] or prev.get("source", "")
            elif not cleaned_sk["category"]:
                cleaned_sk["category"] = "custom"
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
        "prefix_enabled": src.get("prefix_enabled") is not False,
    }


def defaults_payload() -> dict[str, Any]:
    """Full built-in catalog metadata exposed to the Group Editor UI."""
    templates = builtin_templates()
    skills = builtin_skills()
    packs = builtin_packs()
    prefix = builtin_prefix()
    return {
        "alias": ALIAS,
        "base": BASE,
        "channels": list(CHANNELS),
        "languages": list(LANGUAGES),
        "default_template": DEFAULT_TEMPLATE_ID,
        "categories": [dict(c) for c in CATEGORY_META],
        "templates": [dict(t) for t in templates],
        "skills": [dict(s) for s in skills],
        "packs": [dict(p) for p in packs],
        "prefix": dict(prefix) if prefix else None,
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
            "prefix_enabled": True,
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
        "prefix_enabled": src.get("prefix_enabled") is not False,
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


def _trigger_matches(trigger: str, user_lower: str, user_tokens: set[str]) -> bool:
    """Match a when_to_use token against user text.

    Space-delimited English/CJK keywords still match on token boundaries; long
    Chinese sentences from SKILL.md ``whenToUse`` fields also match when a
    keyword (2+ CJK chars, or 4+ Latin letters) appears inline in the request.
    """
    if not trigger:
        return False
    if trigger in user_tokens:
        return True
    if re.search(r"[\u4e00-\u9fff]", trigger):
        return len(trigger) >= 2 and trigger in user_lower
    if len(trigger) >= 4 and trigger.isalpha():
        return trigger in user_lower
    return False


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
        raw_when = sk.get("when_to_use") or ""
        # Sentence-style SKILL.md whenToUse fields may carry an explicit
        # "| kw: ..." keyword tail; match only that tail so prose fragments
        # (e.g. "需要在") do not mount skills on every request.
        match_text = raw_when.split("| kw:", 1)[1] if "| kw:" in raw_when else raw_when
        triggers = {m.group(0).lower() for m in _TOKEN_WORD_RE.finditer(match_text)}
        if any(_trigger_matches(t, user_lower, user_tokens) for t in triggers):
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
    placeholders = {
        "user": user_label or "用户",
        "ida": "未配置，按默认安装位置探测",
        "x64dbg": "未配置，按默认安装位置探测",
        "ghidra": "未配置，按默认安装位置探测",
    }
    body = _fill_placeholders(template["text"], placeholders)
    sections: list[str] = []
    # Always-on leading block (WorkBuddy prefix pack): goes in front of the
    # active template and every skill pack. Rendered in the system payload;
    # in user-channel-only mode it leads the user payload instead (in "both"
    # mode the user payload is only a capped re-anchor; the system segment
    # already carries the full prefix).
    prefix = builtin_prefix()
    if (
        prefix
        and cfg.get("prefix_enabled", True) is not False
        and (not for_user_channel or cfg.get("channel") == "user")
    ):
        sections.append(_fill_placeholders(prefix["text"], placeholders))
    sections.append(body)
    if cfg.get("custom_instructions"):
        sections.append("## 补充指令\n" + _fill_placeholders(cfg["custom_instructions"], placeholders))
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
        sections.append(f"## 激活技能：{sk['name']}\n{_fill_placeholders(sk['content'], placeholders)}")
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
