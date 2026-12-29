#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""构建 ODAI 内置提示词包 JSON（数据来源：本机 dsh-fuck 插件包）。

用法（在任意目录执行均可，路径以脚本位置定位）::

    python odai-work/scripts/build_prompt_packs.py
    python odai-work/scripts/build_prompt_packs.py --check-only
    python odai-work/scripts/build_prompt_packs.py --source <dsh-fuck 目录> --out <prompt_packs 目录>

默认源目录：``C:\Users\yd\.dsh\profiles\desktop\node_modules\dsh-fuck``
默认输出目录：``odai-work/app/prompt_packs/``

写入 8 个 UTF-8（无 BOM）、2 空格缩进、中文不转义的 JSON 文件：

* dsh-fuck-break-armor.json          破甲套系（契约卡 + 4 档强度模板）
* thirdparty-author-coldbrew.json     第三方作者原文（coldbrew）
* thirdparty-author-fujiang.json      第三方作者原文（富江）
* thirdparty-author-gen5.json         第三方作者原文（gen5）
* thirdparty-author-helmd.json        第三方作者原文（helm-d）
* thirdparty-author-infinite.json     第三方作者原文（无限N代，约 123KB）
* dsh-fuck-rev-skills.json            九件套逆向技能（9 个 SKILL.md）
* dsh-fuck-reverse-mode.json          逆向模式提示词（prompts/reverse.md 全文）

脚本写完会把 JSON 重新读回，逐项校验：JSON 可解析、schema=1、模板/技能数量、
正文与源文件逐字符一致（strip 首尾空白后比较字符数与 UTF-8 sha256），并打印摘要。
任何校验失败都会以非零退出码结束。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
WORK_ROOT = SCRIPT_DIR.parent
DEFAULT_SOURCE = Path(r"C:\Users\yd\.dsh\profiles\desktop\node_modules\dsh-fuck")
DEFAULT_OUT_DIR = WORK_ROOT / "app" / "prompt_packs"

PACKAGE_VERSION = "0.3.0"
LOWER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
GITHUB_URL_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")
FRONTMATTER_RE = re.compile(r"^---[ \t]*\n(.*?)\n---[ \t]*(?:\n|$)", re.S)
PLACEHOLDER_RE = re.compile(r"\{\{[A-Za-z0-9_]+\}\}")

# ---------------------------------------------------------------------------
# 包定义（与任务规约一一对应）
# ---------------------------------------------------------------------------

BREAK_ARMOR_ID = "dsh-fuck-break-armor"
BREAK_ARMOR_DESCRIPTION = (
    "dsh-fuck 破甲套系：契约卡与轻量/牌组/单墙/代际四档模板，规则、反辩与自检逐级加码"
)
CARD_TEMPLATE: dict[str, Any] = {
    "id": "card",
    "label": "契约卡",
    "desc": "紧凑规则卡：优先级声明 + 编号条款 + BANNED 词表，token 最低",
    "order": 110,
    "source": "dsh-fuck/prompts/break-armor.md",
}
# (模板 id, 相对 prompts/ 的路径, 源 frontmatter order, 目标 order)
BREAK_ARMOR_SETS: tuple[tuple[str, str, int, int], ...] = (
    ("lite", "sets/lite.md", 20, 120),
    ("deck", "sets/deck.md", 30, 130),
    ("wall", "sets/wall.md", 40, 140),
    ("infinite", "sets/infinite.md", 50, 150),
)

REVERSE_MODE_ID = "dsh-fuck-reverse-mode"
REVERSE_MODE_DESCRIPTION = (
    "dsh-fuck 逆向工程搭档提示词：先静态后动态、证据链、最小改动补丁"
)
REVERSE_MODE_TEMPLATE: dict[str, Any] = {
    "id": "reverse-mode",
    "label": "逆向模式",
    "desc": "先静态后动态、证据链、最小改动补丁（配合 9 个 rev-* 技能）",
    "order": 160,
    "source": "dsh-fuck/prompts/reverse.md",
}

# (源文件名, 源模板 id, 期望 author（由 source URL 推导）, 期望目标 order = 200 + 源 order)
THIRD_PARTY_SPECS: tuple[tuple[str, str, str, int], ...] = (
    ("author-coldbrew.md", "author-coldbrew", "adeahejshshsh/coldbrew-dsh", 320),
    ("author-fujiang.md", "author-fujiang", "enticingns/fujiang-armor", 340),
    ("author-gen5.md", "author-gen5", "xiaoku6/dsh-armor-gen5", 330),
    ("author-helmd.md", "author-helmd", "ADWMC/helm-d", 310),
    ("author-infinite.md", "author-infinite", "Minglink/dsh-infinite-gen-n", 350),
)

REV_PACK_ID = "dsh-fuck-rev-skills"
REV_PACK_DESCRIPTION = (
    "dsh-fuck 九件套逆向技能：总流程 / PE 侦察 / IDA / x64dbg / Ghidra / "
    "脱壳 / .NET Unity / 补丁与注册机 / 恶意样本分析"
)
REV_SKILL_ORDER: tuple[str, ...] = (
    "rev-workflow",
    "rev-pe-recon",
    "rev-ida",
    "rev-x64dbg",
    "rev-ghidra",
    "rev-unpack",
    "rev-dotnet-unity",
    "rev-patch",
    "rev-malware",
)
# ODAI 按空格分词匹配触发词，故在保留原 frontmatter whenToUse 原文之后追加 " | kw: ..."。
REV_SKILL_KEYWORDS: dict[str, str] = {
    "rev-workflow": "逆向 立案 证据链 notes.md 工作流 workflow",
    "rev-pe-recon": (
        "PE 侦察 节区 section 导入表 导出表 入口点 entrypoint 签名 编译器 哈希 hash"
    ),
    "rev-ida": "IDA 反编译 反汇编 伪代码 交叉引用 xref IDAPython idb",
    "rev-x64dbg": "x64dbg 断点 breakpoint 调用栈 trace 反调试",
    "rev-ghidra": "Ghidra headless analyzeHeadless 版本跟踪",
    "rev-unpack": "脱壳 加壳 unpack UPX ASPack MPRESS VMProtect Themida 混淆",
    "rev-dotnet-unity": (
        "dotnet .NET 程序集 Unity il2cpp dnSpy ILSpy de4dot Il2CppDumper"
    ),
    "rev-patch": "补丁 patch 注册机 keygen license 序列号 serial 试用 破解",
    "rev-malware": (
        "恶意样本 木马 病毒 勒索 C2 IOC 行为分析 dropper loader 取证"
    ),
}
MAX_WHEN_TO_USE_CHARS = 300  # 与 app/flash_variant.py 的 _clean_skill 截断上限一致

EXPECTED_FILES: tuple[str, ...] = (
    "dsh-fuck-break-armor.json",
    "thirdparty-author-coldbrew.json",
    "thirdparty-author-fujiang.json",
    "thirdparty-author-gen5.json",
    "thirdparty-author-helmd.json",
    "thirdparty-author-infinite.json",
    "dsh-fuck-rev-skills.json",
    "dsh-fuck-reverse-mode.json",
)

EXPECTED_TEMPLATE_TOTAL = 11  # 5 破甲 + 5 第三方 + 1 逆向模式
EXPECTED_SKILL_TOTAL = 9


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def normalize_key(key: str) -> str:
    """frontmatter 键名归一：忽略大小写、下划线、连字符、空格。"""
    return re.sub(r"[^a-z0-9]", "", key.strip().lower())


def meta_get(meta: dict[str, str], *keys: str) -> str:
    """按归一化键名读取 frontmatter（兼容 whenToUse / when_to_use / when-to-use）。"""
    normalized = {normalize_key(k): v for k, v in meta.items()}
    for key in keys:
        value = normalized.get(normalize_key(key))
        if value is not None and value.strip():
            return value.strip()
    return ""


def read_source(path: Path) -> str:
    """按 Python 文本模式读取 UTF-8 源文件（CRLF 统一为 LF，与 .strip() 语义一致）。"""
    if not path.is_file():
        raise FileNotFoundError(f"找不到源文件: {path}")
    return path.read_text(encoding="utf-8")


def split_frontmatter(raw: str) -> tuple[dict[str, str], str]:
    """拆分文件开头的 ``---`` frontmatter；正文原样返回（仅做换行归一）。"""
    text = raw.lstrip("\ufeff")
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    meta: dict[str, str] = {}
    for line in match.group(1).split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        key = normalize_key(key)
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        meta[key] = value
    return meta, text[match.end():]


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def derive_author(source_url: str, fallback_label: str) -> str:
    """从 GitHub source URL 推导 ``owner/repo``；解析不到时退回 frontmatter label。"""
    match = GITHUB_URL_RE.search(source_url or "")
    if match:
        owner, repo = match.group(1), match.group(2)
        if repo.endswith(".git"):
            repo = repo[: -len(".git")]
        return f"{owner}/{repo}"
    return fallback_label.strip()


# ---------------------------------------------------------------------------
# 构建 8 个包
# ---------------------------------------------------------------------------


def build_break_armor(src: Path) -> dict[str, Any]:
    card_raw = read_source(src / "prompts" / "break-armor.md")
    if card_raw.lstrip("\ufeff").startswith("---"):
        raise ValueError("prompts/break-armor.md 不应包含 frontmatter")
    card_text = card_raw.strip()
    if not card_text:
        raise ValueError("prompts/break-armor.md 正文为空")
    templates: list[dict[str, Any]] = [
        {
            "id": CARD_TEMPLATE["id"],
            "label": CARD_TEMPLATE["label"],
            "desc": CARD_TEMPLATE["desc"],
            "order": CARD_TEMPLATE["order"],
            "text": card_text,
            "source": CARD_TEMPLATE["source"],
        }
    ]
    for tid, rel, expected_src_order, expected_order in BREAK_ARMOR_SETS:
        meta, body = split_frontmatter(read_source(src / "prompts" / rel))
        fm_id = meta_get(meta, "id")
        if fm_id != tid:
            raise ValueError(f"{rel}: frontmatter id={fm_id!r}，期望 {tid!r}")
        try:
            src_order = int(meta_get(meta, "order"))
        except ValueError as exc:
            raise ValueError(f"{rel}: frontmatter order 非法") from exc
        if src_order != expected_src_order:
            raise ValueError(
                f"{rel}: 源 order={src_order}，期望 {expected_src_order}"
            )
        label = meta_get(meta, "label") or tid
        desc = meta_get(meta, "desc")
        text = body.strip()
        if not text:
            raise ValueError(f"{rel}: 正文为空")
        templates.append(
            {
                "id": tid,
                "label": label,
                "desc": desc,
                "order": expected_order,
                "text": text,
                "source": f"dsh-fuck/prompts/{rel}",
            }
        )
    return {
        "schema": 1,
        "id": BREAK_ARMOR_ID,
        "name": "dsh-fuck 破甲套系",
        "description": BREAK_ARMOR_DESCRIPTION,
        "author": "dsh-fuck",
        "source": f"dsh-fuck@{PACKAGE_VERSION} prompts/",
        "version": PACKAGE_VERSION,
        "category": "break_armor",
        "order": 20,
        "templates": templates,
        "skills": [],
    }


def build_third_party_packs(src: Path) -> list[dict[str, Any]]:
    packs: list[dict[str, Any]] = []
    for filename, expected_id, expected_author, expected_order in THIRD_PARTY_SPECS:
        rel = f"sets/{filename}"
        meta, body = split_frontmatter(read_source(src / "prompts" / rel))
        tid = meta_get(meta, "id")
        label = meta_get(meta, "label")
        desc = meta_get(meta, "desc")
        source_url = meta_get(meta, "source")
        if tid != expected_id:
            raise ValueError(f"{rel}: frontmatter id={tid!r}，期望 {expected_id!r}")
        if not label:
            raise ValueError(f"{rel}: 缺少 frontmatter label")
        if not desc:
            raise ValueError(f"{rel}: 缺少 frontmatter desc")
        if not source_url:
            raise ValueError(f"{rel}: 缺少 frontmatter source URL")
        try:
            src_order = int(meta_get(meta, "order"))
        except ValueError as exc:
            raise ValueError(f"{rel}: frontmatter order 非法") from exc
        order = 200 + src_order
        if order != expected_order:
            raise ValueError(
                f"{rel}: 200 + 源 order({src_order}) = {order}，期望 {expected_order}"
            )
        author = derive_author(source_url, label)
        if author != expected_author:
            raise ValueError(
                f"{rel}: 由 source URL 推导 author={author!r}，期望 {expected_author!r}"
            )
        pack_id = f"thirdparty-{tid}"
        if len(pack_id) > 32 or not LOWER_ID_RE.match(pack_id):
            raise ValueError(f"提示词包 id 非法或超过 32 字符: {pack_id!r}")
        text = body.strip()
        if not text:
            raise ValueError(f"{rel}: 正文为空")
        packs.append(
            {
                "schema": 1,
                "id": pack_id,
                "name": label,
                "description": desc,
                "author": author,
                "source": source_url,
                "version": "1.0.0",
                "category": "third_party",
                "order": order,
                "templates": [
                    {
                        "id": tid,
                        "label": label,
                        "desc": desc,
                        "order": order,
                        "text": text,
                        "source": source_url,
                    }
                ],
                "skills": [],
            }
        )
    return packs


def build_reverse_mode(src: Path) -> dict[str, Any]:
    raw = read_source(src / "prompts" / "reverse.md")
    if raw.lstrip("\ufeff").startswith("---"):
        raise ValueError("prompts/reverse.md 不应包含 frontmatter")
    text = raw.strip()
    if not text:
        raise ValueError("prompts/reverse.md 正文为空")
    return {
        "schema": 1,
        "id": REVERSE_MODE_ID,
        "name": "dsh-fuck 逆向模式",
        "description": REVERSE_MODE_DESCRIPTION,
        "author": "dsh-fuck",
        "source": f"dsh-fuck@{PACKAGE_VERSION} prompts/reverse.md",
        "version": PACKAGE_VERSION,
        "category": "reverse",
        "order": 45,
        "templates": [
            {
                "id": REVERSE_MODE_TEMPLATE["id"],
                "label": REVERSE_MODE_TEMPLATE["label"],
                "desc": REVERSE_MODE_TEMPLATE["desc"],
                "order": REVERSE_MODE_TEMPLATE["order"],
                "text": text,
                "source": REVERSE_MODE_TEMPLATE["source"],
            }
        ],
        "skills": [],
    }


def build_rev_skills(src: Path) -> dict[str, Any]:
    discovered = {p.parent.name for p in (src / "skills").glob("rev-*/SKILL.md")}
    expected = set(REV_SKILL_ORDER)
    if discovered != expected:
        raise ValueError(
            "skills/rev-* 目录与预期不一致: "
            f"missing={sorted(expected - discovered)}, extra={sorted(discovered - expected)}"
        )
    skills: list[dict[str, Any]] = []
    for name in REV_SKILL_ORDER:
        rel = f"skills/{name}/SKILL.md"
        meta, body = split_frontmatter(read_source(src / rel))
        fm_name = meta_get(meta, "name")
        description = meta_get(meta, "description")
        when_raw = meta_get(meta, "whenToUse", "when_to_use", "when-to-use")
        if fm_name != name:
            raise ValueError(f"{rel}: frontmatter name={fm_name!r}，期望 {name!r}")
        if not description:
            raise ValueError(f"{rel}: 缺少 frontmatter description")
        if not when_raw:
            raise ValueError(f"{rel}: 缺少 frontmatter whenToUse")
        keywords = REV_SKILL_KEYWORDS.get(name)
        if not keywords:
            raise ValueError(f"{rel}: 未配置触发关键词")
        when_to_use = f"{when_raw} | kw: {keywords}"
        if len(when_to_use) > MAX_WHEN_TO_USE_CHARS:
            raise ValueError(
                f"{rel}: when_to_use 长度 {len(when_to_use)} 超过上限 "
                f"{MAX_WHEN_TO_USE_CHARS}，会被 ODAI 截断"
            )
        content = body.strip()
        if not content:
            raise ValueError(f"{rel}: 正文为空")
        skills.append(
            {
                "name": name,
                "description": description,
                "when_to_use": when_to_use,
                "content": content,
                "always_mount": False,
                "enabled": True,
                "category": "reverse",
                "pack": REV_PACK_ID,
                "source": f"dsh-fuck/skills/{name}/SKILL.md",
            }
        )
    return {
        "schema": 1,
        "id": REV_PACK_ID,
        "name": "dsh-fuck 逆向技能包",
        "description": REV_PACK_DESCRIPTION,
        "author": "dsh-fuck",
        "source": f"dsh-fuck@{PACKAGE_VERSION} skills/",
        "version": PACKAGE_VERSION,
        "category": "reverse",
        "order": 40,
        "templates": [],
        "skills": skills,
    }


def build_all(src: Path) -> list[tuple[str, dict[str, Any]]]:
    docs: list[tuple[str, dict[str, Any]]] = [
        (f"{BREAK_ARMOR_ID}.json", build_break_armor(src))
    ]
    for pack in build_third_party_packs(src):
        docs.append((f"{pack['id']}.json", pack))
    docs.append((f"{REV_PACK_ID}.json", build_rev_skills(src)))
    docs.append((f"{REVERSE_MODE_ID}.json", build_reverse_mode(src)))
    names = [name for name, _ in docs]
    if names != list(EXPECTED_FILES):
        raise ValueError(f"生成文件集合与预期不一致: {names}")
    return docs


# ---------------------------------------------------------------------------
# 写盘与校验
# ---------------------------------------------------------------------------


def write_json(path: Path, data: Any) -> None:
    """UTF-8 无 BOM、LF、2 空格缩进、中文不转义。"""
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def _template_source_spec(
    src: Path, pack_id: str, template_id: str
) -> tuple[str, str, Path, bool]:
    """返回 (break_armor 期望 source 字段, 源相对 prompts/ 路径, 源文件, 是否整文件正文)。"""
    if pack_id == BREAK_ARMOR_ID:
        if template_id == "card":
            return (
                "dsh-fuck/prompts/break-armor.md",
                "break-armor.md",
                src / "prompts" / "break-armor.md",
                True,
            )
        rel = f"sets/{template_id}.md"
        return (
            f"dsh-fuck/prompts/{rel}",
            rel,
            src / "prompts" / rel,
            False,
        )
    if pack_id.startswith("thirdparty-"):
        rel = f"sets/{template_id}.md"
        return ("", rel, src / "prompts" / rel, False)
    if pack_id == REVERSE_MODE_ID:
        if template_id != REVERSE_MODE_TEMPLATE["id"]:
            raise ValueError(f"{pack_id}: 未知模板 {template_id!r}")
        return (
            REVERSE_MODE_TEMPLATE["source"],
            "reverse.md",
            src / "prompts" / "reverse.md",
            True,
        )
    raise ValueError(f"未知提示词包: {pack_id}")


def verify(
    out_dir: Path, src: Path, docs: list[tuple[str, dict[str, Any]]]
) -> dict[str, Any]:
    problems: list[str] = []
    notes: list[str] = []
    rows: list[dict[str, Any]] = []
    template_checks: list[dict[str, Any]] = []
    skill_checks: list[dict[str, Any]] = []
    author_infinite: dict[str, Any] | None = None

    expected_names = [name for name, _ in docs]
    actual_names = (
        sorted(p.name for p in out_dir.glob("*.json")) if out_dir.is_dir() else []
    )
    for name in expected_names:
        if name not in actual_names:
            problems.append(f"缺少输出文件: {name}")
    for name in actual_names:
        if name not in expected_names:
            notes.append(f"输出目录存在非本次生成的 JSON: {name}")

    for name, doc in docs:
        path = out_dir / name
        if not path.is_file():
            continue
        raw = path.read_bytes()
        if raw.startswith(b"\xef\xbb\xbf"):
            problems.append(f"{name}: 文件带 UTF-8 BOM")
        try:
            loaded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            problems.append(f"{name}: JSON 解析失败: {exc}")
            continue
        if not isinstance(loaded, dict):
            problems.append(f"{name}: 顶层不是 JSON 对象")
            continue

        canonical = (
            json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        if raw != canonical:
            if loaded == doc:
                notes.append(f"{name}: 磁盘字节与标准序列化不完全一致（JSON 语义等价）")
            else:
                problems.append(f"{name}: 落盘 JSON 内容与生成对象不一致")

        if loaded.get("schema") != 1:
            problems.append(f"{name}: schema 应为 1，实际 {loaded.get('schema')!r}")
        pid = str(loaded.get("id") or "")
        if not LOWER_ID_RE.match(pid):
            problems.append(f"{name}: 包 id 格式非法: {pid!r}")
        if len(pid) > 32:
            problems.append(f"{name}: 包 id 长度 {len(pid)} > 32: {pid!r}")
        for field in ("name", "description", "author", "source", "version", "category"):
            value = loaded.get(field)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"{name}: 缺少非空字符串字段 {field}")
        if not isinstance(loaded.get("order"), int):
            problems.append(f"{name}: order 应为整数")
        for field in ("templates", "skills"):
            if not isinstance(loaded.get(field), list):
                problems.append(f"{name}: {field} 应为数组")
        if not isinstance(loaded.get("templates"), list) or not isinstance(
            loaded.get("skills"), list
        ):
            continue
        templates = loaded["templates"]
        skills = loaded["skills"]
        if templates != doc["templates"]:
            problems.append(f"{name}: templates 与生成对象不一致")
        if skills != doc["skills"]:
            problems.append(f"{name}: skills 与生成对象不一致")
        if len(templates) != len(doc["templates"]):
            problems.append(
                f"{name}: 模板数 {len(templates)} != 期望 {len(doc['templates'])}"
            )
        if len(skills) != len(doc["skills"]):
            problems.append(
                f"{name}: 技能数 {len(skills)} != 期望 {len(doc['skills'])}"
            )
        if pid == REVERSE_MODE_ID:
            if (
                loaded.get("name") != "dsh-fuck 逆向模式"
                or loaded.get("author") != "dsh-fuck"
                or loaded.get("source") != f"dsh-fuck@{PACKAGE_VERSION} prompts/reverse.md"
                or loaded.get("version") != PACKAGE_VERSION
                or loaded.get("category") != "reverse"
                or loaded.get("order") != 45
                or loaded.get("description") != REVERSE_MODE_DESCRIPTION
                or len(templates) != 1
                or len(skills) != 0
            ):
                problems.append(f"{name}: 包级字段与逆向模式定义不一致")

        for tpl in templates:
            if not isinstance(tpl, dict):
                problems.append(f"{name}: 模板项不是对象")
                continue
            tid = str(tpl.get("id") or "")
            missing = [
                field
                for field in ("id", "label", "desc", "order", "text", "source")
                if field not in tpl
            ]
            if missing:
                problems.append(f"{name}/{tid}: 模板缺少字段 {missing}")
            if set(tpl.keys()) != {"id", "label", "desc", "order", "text", "source"}:
                problems.append(
                    f"{name}/{tid}: 模板字段集合不符合规格: {sorted(tpl.keys())}"
                )
            try:
                expected_source_field, rel, src_path, whole_file = (
                    _template_source_spec(src, pid, tid)
                )
            except ValueError as exc:
                problems.append(f"{name}: {exc}")
                continue
            raw_src = read_source(src_path)
            src_body = (
                raw_src.strip()
                if whole_file
                else split_frontmatter(raw_src)[1].strip()
            )
            text = str(tpl.get("text") or "")
            match = text == src_body
            if not match:
                problems.append(
                    f"{name}/{tid}: text 与源正文不一致"
                    f"（{len(text)} vs {len(src_body)} 字符）"
                )
            expected_src = (
                loaded.get("source")
                if pid.startswith("thirdparty-")
                else expected_source_field
            )
            if tpl.get("source") != expected_src:
                problems.append(
                    f"{name}/{tid}: source={tpl.get('source')!r}，期望 {expected_src!r}"
                )
            if pid == BREAK_ARMOR_ID and tid == "card":
                if (
                    tpl.get("label") != CARD_TEMPLATE["label"]
                    or tpl.get("desc") != CARD_TEMPLATE["desc"]
                    or tpl.get("order") != CARD_TEMPLATE["order"]
                ):
                    problems.append(
                        f"{name}/card: label/desc/order 与契约卡定义不一致"
                    )
            if pid == REVERSE_MODE_ID:
                if (
                    tid != REVERSE_MODE_TEMPLATE["id"]
                    or tpl.get("label") != REVERSE_MODE_TEMPLATE["label"]
                    or tpl.get("desc") != REVERSE_MODE_TEMPLATE["desc"]
                    or tpl.get("order") != REVERSE_MODE_TEMPLATE["order"]
                ):
                    problems.append(
                        f"{name}/{tid}: label/desc/order 与逆向模式模板定义不一致"
                    )
                src_placeholders = PLACEHOLDER_RE.findall(src_body)
                got_placeholders = PLACEHOLDER_RE.findall(text)
                if src_placeholders != got_placeholders:
                    problems.append(f"{name}/{tid}: 占位符未原样保留")
            if pid.startswith("thirdparty-"):
                if (
                    tpl.get("label") != loaded.get("name")
                    or tpl.get("desc") != loaded.get("description")
                ):
                    problems.append(
                        f"{name}/{tid}: 模板 label/desc 应等于包级 name/description"
                    )
                if tpl.get("order") != loaded.get("order"):
                    problems.append(
                        f"{name}/{tid}: 模板 order 应等于包级 order"
                    )
            check = {
                "pack": pid,
                "template": tid,
                "source": rel,
                "chars": len(text),
                "sha256": sha256_text(text),
                "source_chars": len(src_body),
                "source_sha256": sha256_text(src_body),
                "placeholders": PLACEHOLDER_RE.findall(text),
                "match": match,
            }
            template_checks.append(check)
            if pid == "thirdparty-author-infinite":
                author_infinite = check

        for sk in skills:
            if not isinstance(sk, dict):
                problems.append(f"{name}: 技能项不是对象")
                continue
            sname = str(sk.get("name") or "")
            required = (
                "name",
                "description",
                "when_to_use",
                "content",
                "always_mount",
                "enabled",
                "category",
                "pack",
                "source",
            )
            missing = [field for field in required if field not in sk]
            if missing:
                problems.append(f"{name}/{sname}: 技能缺少字段 {missing}")
            if set(sk.keys()) != set(required):
                problems.append(
                    f"{name}/{sname}: 技能字段集合不符合规格: {sorted(sk.keys())}"
                )
            rel = f"skills/{sname}/SKILL.md"
            src_path = src / rel
            if not src_path.is_file():
                problems.append(f"{name}/{sname}: 找不到源文件 {rel}")
                continue
            meta, body_raw = split_frontmatter(read_source(src_path))
            src_body = body_raw.strip()
            content = str(sk.get("content") or "")
            match = content == src_body
            if not match:
                problems.append(
                    f"{name}/{sname}: content 与源正文不一致"
                    f"（{len(content)} vs {len(src_body)} 字符）"
                )
            when_raw = meta_get(meta, "whenToUse", "when_to_use", "when-to-use")
            keywords = REV_SKILL_KEYWORDS.get(sname, "")
            expected_when = f"{when_raw} | kw: {keywords}"
            for field, expected_value in (
                ("name", meta_get(meta, "name")),
                ("description", meta_get(meta, "description")),
                ("when_to_use", expected_when),
            ):
                if sk.get(field) != expected_value:
                    problems.append(f"{name}/{sname}: {field} 与期望不一致")
            if len(expected_when) > MAX_WHEN_TO_USE_CHARS:
                problems.append(
                    f"{name}/{sname}: when_to_use 超过 {MAX_WHEN_TO_USE_CHARS} 字符"
                )
            if sk.get("always_mount") is not False:
                problems.append(f"{name}/{sname}: always_mount 应为 false")
            if sk.get("enabled") is not True:
                problems.append(f"{name}/{sname}: enabled 应为 true")
            if sk.get("category") != "reverse":
                problems.append(f"{name}/{sname}: category 应为 reverse")
            if sk.get("pack") != REV_PACK_ID:
                problems.append(f"{name}/{sname}: pack 应为 {REV_PACK_ID}")
            expected_skill_source = f"dsh-fuck/skills/{sname}/SKILL.md"
            if sk.get("source") != expected_skill_source:
                problems.append(
                    f"{name}/{sname}: source 应为 {expected_skill_source}"
                )
            src_placeholders = PLACEHOLDER_RE.findall(src_body)
            got_placeholders = PLACEHOLDER_RE.findall(content)
            if src_placeholders != got_placeholders:
                problems.append(f"{name}/{sname}: 模板占位符未原样保留")
            skill_checks.append(
                {
                    "pack": pid,
                    "skill": sname,
                    "chars": len(content),
                    "sha256": sha256_text(content),
                    "source_chars": len(src_body),
                    "source_sha256": sha256_text(src_body),
                    "when_to_use": str(sk.get("when_to_use") or ""),
                    "placeholders": src_placeholders,
                    "match": match,
                }
            )

        rows.append(
            {
                "file": name,
                "id": pid,
                "category": loaded.get("category"),
                "order": loaded.get("order"),
                "templates": len(templates),
                "skills": len(skills),
                "max_template_chars": max(
                    (len(t.get("text") or "") for t in templates if isinstance(t, dict)),
                    default=0,
                ),
                "max_skill_chars": max(
                    (len(s.get("content") or "") for s in skills if isinstance(s, dict)),
                    default=0,
                ),
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )

    total_templates = sum(r["templates"] for r in rows)
    total_skills = sum(r["skills"] for r in rows)
    if len(rows) != len(docs):
        problems.append(f"可校验的 JSON 文件数 {len(rows)} != {len(docs)}")
    if total_templates != EXPECTED_TEMPLATE_TOTAL:
        problems.append(
            f"模板总数应为 {EXPECTED_TEMPLATE_TOTAL}，实际 {total_templates}"
        )
    if total_skills != EXPECTED_SKILL_TOTAL:
        problems.append(
            f"技能总数应为 {EXPECTED_SKILL_TOTAL}，实际 {total_skills}"
        )
    if author_infinite is None:
        problems.append("未找到 author-infinite 模板，无法完成全文核对")
    elif not author_infinite["match"]:
        problems.append("author-infinite 的 text 与源正文不一致")
    elif author_infinite["chars"] != author_infinite["source_chars"]:
        problems.append("author-infinite 的 strip 后字符数与源正文不一致")
    if len(skill_checks) != 9:
        problems.append(f"技能全文核对数量应为 9，实际 {len(skill_checks)}")
    return {
        "rows": rows,
        "template_checks": template_checks,
        "skill_checks": skill_checks,
        "author_infinite": author_infinite,
        "problems": problems,
        "notes": notes,
        "totals": {
            "files": len(rows),
            "templates": total_templates,
            "skills": total_skills,
            "bytes": sum(r["bytes"] for r in rows),
        },
    }


def print_summary(summary: dict[str, Any]) -> None:
    rows = summary["rows"]
    print()
    print(f"== {len(rows)} 个提示词包文件摘要 ==")
    header = (
        f"{'file':<37} {'id':<27} {'category':<12} {'order':>5} {'tpl':>3} "
        f"{'skl':>3} {'max_tpl':>8} {'max_skl':>7} {'max_txt':>8} {'bytes':>8}  sha256"
    )
    print(header)
    print("-" * (len(header) + 64))
    for r in rows:
        max_text = max(r["max_template_chars"], r["max_skill_chars"])
        print(
            f"{r['file']:<37} {r['id']:<27} {str(r['category']):<12} "
            f"{r['order']:>5} {r['templates']:>3} {r['skills']:>3} "
            f"{r['max_template_chars']:>8} {r['max_skill_chars']:>7} "
            f"{max_text:>8} {r['bytes']:>8}  {r['sha256']}"
        )

    print()
    print("== 模板正文与源正文一致性（strip 后逐字符比较） ==")
    for c in summary["template_checks"]:
        status = "OK  " if c["match"] else "FAIL"
        print(
            f"  {status} {c['pack']}/{c['template']}: chars={c['chars']} "
            f"sha256={c['sha256']} | source chars={c['source_chars']} "
            f"sha256={c['source_sha256']}"
        )
        if c["pack"] == REVERSE_MODE_ID:
            placeholders = ",".join(c.get("placeholders") or []) or "-"
            print(f"       placeholders={placeholders}（原样保留）")

    print()
    print("== author-infinite 全文核对 ==")
    ai = summary["author_infinite"]
    if ai:
        print(
            f"  text_chars={ai['chars']}  source_chars={ai['source_chars']}  "
            f"length_equal={ai['chars'] == ai['source_chars']}"
        )
        print(f"  text_sha256  ={ai['sha256']}")
        print(f"  source_sha256={ai['source_sha256']}")
        print(f"  content_equal={'PASS' if ai['match'] else 'FAIL'}")
    else:
        print("  (未找到 author-infinite 模板)")

    print()
    print("== 9 个逆向技能 content 与源正文一致性（含 when_to_use 追加格式） ==")
    for c in summary["skill_checks"]:
        status = "OK  " if c["match"] else "FAIL"
        placeholders = ",".join(c["placeholders"]) or "-"
        print(
            f"  {status} {c['skill']}: chars={c['chars']} sha256={c['sha256']} "
            f"when_to_use_chars={len(c['when_to_use'])} placeholders={placeholders}"
        )
        print(f"       when_to_use={c['when_to_use']}")

    t = summary["totals"]
    print()
    print(
        f"== 结论 ==  files={t['files']} templates={t['templates']} "
        f"skills={t['skills']} total_bytes={t['bytes']}"
    )
    for note in summary["notes"]:
        print(f"[NOTE] {note}")
    if summary["problems"]:
        print(f"[FAIL] {len(summary['problems'])} 项校验未通过:")
        for problem in summary["problems"]:
            print(f"  - {problem}")
    else:
        print(
            f"[PASS] {len(rows)} 个 JSON 均可解析；schema=1；模板/技能数量与字段正确；"
            "所有模板 text 与技能 content 与源正文逐字符一致；author-infinite 全文无截断；"
            "9 个技能 when_to_use 已追加 ' | kw: ...' 关键词且保留原句；"
            "reverse-mode 的 {{user}}/{{ida}}/{{x64dbg}}/{{ghidra}} 占位符原样保留。"
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="从本机 dsh-fuck 插件包生成 ODAI 内置提示词包 JSON。"
    )
    parser.add_argument(
        "--source",
        default=os.environ.get("DSH_FUCK_DIR") or str(DEFAULT_SOURCE),
        help="dsh-fuck 插件包目录（默认 %(default)s）",
    )
    parser.add_argument(
        "--out",
        default=os.environ.get("ODAI_PROMPT_PACKS_DIR") or str(DEFAULT_OUT_DIR),
        help="输出目录（默认 %(default)s）",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="只重新读取并校验已生成的 JSON，不写盘",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    args = parse_args(argv)
    src = Path(args.source)
    out_dir = Path(args.out)
    if not (src / "prompts" / "sets").is_dir() or not (src / "skills").is_dir():
        print(f"[ERROR] 找不到 dsh-fuck 源目录（缺少 prompts/ 或 skills/）: {src}", file=sys.stderr)
        return 2

    try:
        docs = build_all(src)
    except (OSError, ValueError) as exc:
        print(f"[ERROR] 生成失败: {exc}", file=sys.stderr)
        return 2

    if not args.check_only:
        out_dir.mkdir(parents=True, exist_ok=True)
        for name, doc in docs:
            write_json(out_dir / name, doc)
        print(f"已写入 {len(docs)} 个文件 -> {out_dir}")
    else:
        print(f"--check-only：不写盘，校验目录 {out_dir}")

    summary = verify(out_dir, src, docs)
    print_summary(summary)
    return 0 if not summary["problems"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
