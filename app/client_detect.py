"""Gateway client identification and safe metadata extraction.

Always runs on gateway requests independent of content_audit / trace_store,
capturing only whitelisted non-secret client headers (never bodies or credentials).
"""

from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import urlsplit

# Whitelisted safe request headers to preserve for client identification and diagnostics.
SAFE_HEADERS: tuple[str, ...] = (
    "user-agent",
    "accept",
    "content-type",
    "accept-language",
    "x-title",
    "x-client-name",
    "x-app-name",
    "x-application-name",
    "x-client",
    "x-client-version",
    "x-ide-name",
    "originator",
    "anthropic-client",
    "x-goog-api-client",
    "x-opencode-client",
    "x-codex-client",
    "x-cursor-client-version",
    "x-stainless-client",
    "x-stainless-lang",
    "x-stainless-os",
    "x-stainless-arch",
    "x-stainless-package-version",
    "x-stainless-runtime",
    "x-stainless-runtime-version",
)

URL_HEADERS: tuple[str, ...] = ("http-referer", "referer", "origin")

_INLINE_SECRET_RE = re.compile(
    r"(?i)\b(?:bearer\s+[^\s\"']+|sk-[\w.-]{8,}|"
    r"(?:api[_-]?key|password|authorization|cookie|secret|access_token)\s*[:=]\s*[^\s,;]+)"
)

# Canonical built-in client catalog: (id, display_name, category)
# Mirrors static/icons/clients/<id>.svg and frontend/src/clientIcons.js.
CLIENT_CATALOG: tuple[tuple[str, str, str], ...] = (
    # Coding CLI / Agents
    ("claude-code", "Claude Code", "cli"),
    ("codex", "Codex", "cli"),
    ("opencode", "OpenCode", "cli"),
    ("pi", "Pi", "cli"),
    ("gemini-cli", "Gemini CLI", "cli"),
    ("antigravity-cli", "Antigravity CLI", "cli"),
    ("github-copilot-cli", "GitHub Copilot CLI", "cli"),
    ("amp", "Amp", "cli"),
    ("cline", "Cline", "cli"),
    ("kilo-code", "Kilo Code", "cli"),
    ("roo-code", "Roo Code", "cli"),
    ("aider", "Aider", "cli"),
    ("goose", "Goose", "cli"),
    ("openhands", "OpenHands", "cli"),
    ("factory-droid", "Factory Droid", "cli"),
    ("crush", "Crush", "cli"),
    ("mistral-vibe", "Mistral Vibe", "cli"),
    ("grok-build", "Grok Build", "cli"),
    ("devin", "Devin", "cli"),
    ("warp", "Warp", "cli"),
    ("augment-code", "Augment Code", "cli"),
    ("jetbrains-junie", "JetBrains Junie", "cli"),
    ("rovo-dev", "Rovo Dev", "cli"),
    ("zencoder", "Zencoder", "cli"),
    ("command-code", "Command Code", "cli"),
    ("autohand-code", "Autohand Code", "cli"),
    ("deep-agents", "Deep Agents", "cli"),
    ("dexto", "Dexto", "cli"),
    ("pochi", "Pochi", "cli"),
    ("firebender", "Firebender", "cli"),
    ("kimchi", "Kimchi", "cli"),
    ("mux", "Mux", "cli"),
    ("tabnine-cli", "Tabnine CLI", "cli"),
    ("reasonix", "Reasonix", "cli"),
    ("sarvam-code", "Sarvam Code", "cli"),
    ("zenflow", "Zenflow", "cli"),
    ("stakpak", "Stakpak", "cli"),
    ("vt-code", "VT Code", "cli"),
    ("poolside", "Poolside", "cli"),
    ("octomind", "Octomind", "cli"),
    # Domestic / Chinese Coding & AI Agents
    ("kimi-code", "Kimi Code", "cn"),
    ("qoder", "Qoder", "cn"),
    ("qwen-code", "Qwen Code", "cn"),
    ("zcode", "ZCode", "cn"),
    ("workbuddy", "WorkBuddy", "cn"),
    ("codebuddy", "CodeBuddy", "cn"),
    ("trae", "TRAE", "cn"),
    ("trae-solo", "TRAE SOLO", "cn"),
    ("mimo-code", "MiMo Code", "cn"),
    ("deepseek-harness", "DeepSeek Harness", "cn"),
    ("minimax-code", "MiniMax Code", "cn"),
    ("lingma", "通义灵码", "cn"),
    ("comate", "文心快码", "cn"),
    ("codearts", "CodeArts", "cn"),
    ("doubao-work", "豆包工作", "cn"),
    ("kimi", "Kimi", "cn"),
    ("coze", "扣子", "cn"),
    ("minimax-agent", "MiniMax Agent", "cn"),
    ("miaoda", "百度秒哒", "cn"),
    ("yuanbao", "腾讯元宝", "cn"),
    ("qclaw", "QClaw", "cn"),
    ("autoclaw", "AutoClaw", "cn"),
    ("lobsterai", "LobsterAI", "cn"),
    ("copaw", "CoPaw", "cn"),
    ("hiclaw", "HiClaw", "cn"),
    ("ali-wukong", "阿里悟空", "cn"),
    ("step-ai", "阶跃 AI", "cn"),
    ("chatglm", "智谱清言", "cn"),
    # IDEs & Editor Extensions
    ("cursor", "Cursor", "ide"),
    ("windsurf", "Windsurf", "ide"),
    ("antigravity", "Antigravity", "ide"),
    ("kiro", "Kiro", "ide"),
    ("zed", "Zed", "ide"),
    ("vscode", "VS Code", "ide"),
    ("visual-studio", "Visual Studio", "ide"),
    ("jetbrains", "JetBrains", "ide"),
    ("replit", "Replit", "ide"),
    ("void", "Void", "ide"),
    ("pearai", "PearAI", "ide"),
    ("theia", "Theia", "ide"),
    ("positron", "Positron", "ide"),
    ("android-studio", "Android Studio", "ide"),
    ("xcode", "Xcode", "ide"),
    ("neovim", "Neovim", "ide"),
    ("continue", "Continue", "ide"),
    ("tabnine", "Tabnine", "ide"),
    ("cody", "Cody", "ide"),
    ("codegeex", "CodeGeeX", "ide"),
    # Agent Workspaces & Desktop Wrappers
    ("t3-code", "T3 Code", "workspace"),
    ("aionui", "AionUi", "workspace"),
    ("craft-agents", "Craft Agents", "workspace"),
    ("openwork", "OpenWork", "workspace"),
    ("conductor", "Conductor", "workspace"),
    ("superset", "Superset", "workspace"),
    ("vibe-kanban", "Vibe Kanban", "workspace"),
    ("codexbar", "CodexBar", "workspace"),
    ("claude-code-ui", "Claude Code UI", "workspace"),
    ("claudia", "Claudia", "workspace"),
    ("opcode", "Opcode", "workspace"),
    ("happy", "Happy", "workspace"),
    ("openchamber", "OpenChamber", "workspace"),
    ("codepilot", "CodePilot", "workspace"),
    ("cloudcli", "CloudCLI", "workspace"),
    ("cmux", "cmux", "workspace"),
    ("diff", "Diff", "workspace"),
    ("emdash", "Emdash", "workspace"),
    ("crystal", "Crystal", "workspace"),
    ("nimbalyst", "Nimbalyst", "workspace"),
    ("toad", "Toad", "workspace"),
    ("acpx", "acpx", "workspace"),
    ("nori-cli", "Nori CLI", "workspace"),
    ("hydra", "Hydra", "workspace"),
    # Autonomous & General Agents
    ("openclaw", "OpenClaw", "agent"),
    ("hermes-agent", "Hermes Agent", "agent"),
    ("nanobot", "NanoBot", "agent"),
    ("zeroclaw", "ZeroClaw", "agent"),
    ("picoclaw", "PicoClaw", "agent"),
    ("nanoclaw", "NanoClaw", "agent"),
    ("ironclaw", "IronClaw", "agent"),
    ("microclaw", "MicroClaw", "agent"),
    ("nullclaw", "NullClaw", "agent"),
    ("tinyclaw", "TinyClaw", "agent"),
    ("openfang", "OpenFang", "agent"),
    ("letta", "Letta", "agent"),
    ("claude-cowork", "Claude Cowork", "agent"),
    ("chatgpt-agent", "ChatGPT Agent", "agent"),
    ("manus", "Manus", "agent"),
    ("genspark", "Genspark", "agent"),
    ("open-interpreter", "Open Interpreter", "agent"),
    ("agent-zero", "Agent Zero", "agent"),
    ("autogpt", "AutoGPT", "agent"),
    ("babyagi", "BabyAGI", "agent"),
    ("lindy", "Lindy", "agent"),
    ("multion", "MultiOn", "agent"),
    ("skyvern", "Skyvern", "agent"),
    ("browser-use", "Browser Use", "agent"),
    # Desktop & Web Chat Clients
    ("cherry-studio", "Cherry Studio", "chat"),
    ("chatbox", "Chatbox", "chat"),
    ("lobehub", "LobeHub", "chat"),
    ("open-webui", "Open WebUI", "chat"),
    ("nextchat", "NextChat", "chat"),
    ("librechat", "LibreChat", "chat"),
    ("anythingllm", "AnythingLLM", "chat"),
    ("lm-studio", "LM Studio", "chat"),
    ("ollama", "Ollama", "chat"),
    ("jan", "Jan", "chat"),
    ("msty", "Msty", "chat"),
    ("typingmind", "TypingMind", "chat"),
    ("chatwise", "ChatWise", "chat"),
    ("chatall", "ChatALL", "chat"),
    ("boltai", "BoltAI", "chat"),
    ("mindmac", "MindMac", "chat"),
    ("enchanted", "Enchanted", "chat"),
    ("pal-chat", "Pal Chat", "chat"),
    ("rikkahub", "RikkaHub", "chat"),
    ("kelivo", "Kelivo", "chat"),
    ("sillytavern", "SillyTavern", "chat"),
    ("page-assist", "Page Assist", "chat"),
    ("chatgpt", "ChatGPT", "chat"),
    ("claude", "Claude", "chat"),
    ("gemini", "Gemini", "chat"),
    ("perplexity", "Perplexity", "chat"),
    ("poe", "Poe", "chat"),
    ("monica", "Monica", "chat"),
    # App Builders & Workflow Tools
    ("lovable", "Lovable", "builder"),
    ("bolt-new", "Bolt.new", "builder"),
    ("v0", "v0", "builder"),
    ("replit-agent", "Replit Agent", "builder"),
    ("base44", "Base44", "builder"),
    ("firebase-studio", "Firebase Studio", "builder"),
    ("dyad", "Dyad", "builder"),
    ("open-lovable", "Open Lovable", "builder"),
    ("tempo", "Tempo", "builder"),
    ("emergent", "Emergent", "builder"),
    ("mocha", "Mocha", "builder"),
    ("figma-make", "Figma Make", "builder"),
    ("dify", "Dify", "builder"),
    ("n8n", "n8n", "builder"),
    ("flowise", "Flowise", "builder"),
    ("langflow", "Langflow", "builder"),
    # Common SDKs & Generic Callers
    ("openai-sdk", "OpenAI SDK", "other"),
    ("anthropic-sdk", "Anthropic SDK", "other"),
    ("curl", "cURL", "other"),
    ("python", "Python", "other"),
    ("nodejs", "Node.js", "other"),
    ("browser", "浏览器", "other"),
)

CLIENT_NAMES: dict[str, str] = {cid: name for cid, name, _ in CLIENT_CATALOG}
VALID_CLIENT_IDS: frozenset[str] = frozenset(CLIENT_NAMES) | frozenset({"default"})

# Ordered detection rules: more specific multi-word / prefixed names MUST appear before shorter ones.
_SPECIFIC_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (cid, re.compile(pat, re.I))
    for cid, pat in (
        # Specific compound / disambiguated agents first
        ("claude-code-ui", r"claude[-_ ]?code[-_ ]?ui"),
        ("claude-cowork", r"claude[-_ ]?cowork"),
        ("claude-code", r"claude[-_ ]?(?:code|cli)"),
        ("codexbar", r"(?:^|[^a-z0-9])codexbar(?:$|[^a-z0-9])"),
        ("codex", r"(?:^|[^a-z0-9])codex(?:[-_ ]?(?:cli|rs|vscode|desktop|agent))*(?:$|[^a-z0-9])"),
        ("opencode", r"open[-_ ]?code"),
        ("antigravity-cli", r"antigravity[-_ ]?cli"),
        ("antigravity", r"\bantigravity\b"),
        ("gemini-cli", r"gemini[-_ ]?cli"),
        ("github-copilot-cli", r"(?:github[-_ ]?)?copilot[-_ ]?cli|githubcopilot"),
        ("kimi-code", r"kimi[-_ ]?(?:code|cli)"),
        ("qwen-code", r"qwen[-_ ]?(?:code|cli)"),
        ("trae-solo", r"trae[-_ ]?solo"),
        ("trae", r"\btrae\b"),
        ("mimo-code", r"(?:mimo|xiaomi)[-_ ]?code"),
        ("deepseek-harness", r"deepseek[-_ ]?harness"),
        ("minimax-code", r"minimax[-_ ]?(?:code|cli)"),
        ("minimax-agent", r"minimax[-_ ]?agent"),
        ("workbuddy", r"work[-_ ]?buddy"),
        ("codebuddy", r"code[-_ ]?buddy"),
        ("qoder", r"\bqoder\b"),
        ("zcode", r"(?:^|[^a-z0-9])z[-_ ]?code(?:$|[^a-z0-9])|zcode\.z\.ai"),
        ("lingma", r"lingma|tongyi[-_ ]?lingma|通义灵码"),
        ("comate", r"\bcomate\b|文心快码"),
        ("codearts", r"codearts|code[-_ ]?arts"),
        ("doubao-work", r"doubao[-_ ]?work|豆包工作"),
        ("miaoda", r"miaoda|秒哒"),
        ("yuanbao", r"yuanbao|腾讯元宝|元宝"),
        ("ali-wukong", r"ali[-_ ]?wukong|阿里悟空"),
        ("step-ai", r"step[-_ ]?ai|stepfun|阶跃"),
        ("chatglm", r"chatglm|qingyan|智谱清言"),
        ("coze", r"\bcoze\b|扣子"),
        # Claw / Paw / Fang family
        ("openclaw", r"open[-_ ]?claw"),
        ("qclaw", r"\bqclaw\b"),
        ("autoclaw", r"auto[-_ ]?claw"),
        ("lobsterai", r"lobster[-_ ]?ai"),
        ("copaw", r"\bcopaw\b"),
        ("hiclaw", r"\bhiclaw\b"),
        ("zeroclaw", r"zero[-_ ]?claw"),
        ("picoclaw", r"pico[-_ ]?claw"),
        ("nanoclaw", r"nano[-_ ]?claw"),
        ("ironclaw", r"iron[-_ ]?claw"),
        ("microclaw", r"micro[-_ ]?claw"),
        ("nullclaw", r"null[-_ ]?claw"),
        ("tinyclaw", r"tiny[-_ ]?claw"),
        ("openfang", r"open[-_ ]?fang"),
        # Coding CLIs & Agents
        ("kilo-code", r"kilo[-_ ]?code"),
        ("roo-code", r"roo[-_ ]?code|roo[-_ ]?cline"),
        ("cline", r"\bcline\b"),
        ("aider", r"\baider\b"),
        ("openhands", r"open[-_ ]?hands"),
        ("factory-droid", r"factory[-_ ]?droid|\bdroid[-_ ]?cli\b"),
        ("mistral-vibe", r"mistral[-_ ]?vibe"),
        ("grok-build", r"grok[-_ ]?build"),
        ("augment-code", r"augment[-_ ]?code|\baugment\b"),
        ("jetbrains-junie", r"jetbrains[-_ ]?junie|\bjunie\b"),
        ("rovo-dev", r"rovo[-_ ]?dev"),
        ("zencoder", r"\bzencoder\b"),
        ("command-code", r"command[-_ ]?code"),
        ("autohand-code", r"autohand(?:[-_ ]?code)?"),
        ("deep-agents", r"deep[-_ ]?agents"),
        ("dexto", r"\bdexto\b"),
        ("pochi", r"\bpochi\b"),
        ("firebender", r"firebender"),
        ("kimchi", r"\bkimchi\b"),
        ("tabnine-cli", r"tabnine[-_ ]?cli"),
        ("reasonix", r"\breasonix\b"),
        ("sarvam-code", r"sarvam[-_ ]?code"),
        ("zenflow", r"\bzenflow\b"),
        ("stakpak", r"\bstakpak\b"),
        ("vt-code", r"vt[-_ ]?code"),
        ("poolside", r"\bpoolside\b"),
        ("octomind", r"\boctomind\b"),
        ("goose", r"(?:^|[\s/])goose(?:[-_ ]?(?:cli|agent|desktop))?(?:$|[/\s])"),
        ("crush", r"(?:^|[\s/])crush(?:[-_ ]?cli)?(?:$|[/\s])"),
        ("devin", r"\bdevin\b"),
        ("warp", r"(?:^|[\s/])warp(?:[-_ ]?terminal)?(?:$|[/\s])|warp\.dev"),
        ("amp", r"(?:^|[\s/])amp(?:[-_ ]?(?:cli|code))?(?:$|[/\s])|ampcode"),
        ("pi", r"(?:^|[\s/])pi(?:[-_ ]?(?:coding[-_ ]?agent|agent|cli))?(?:$|[/\s])"),
        # Agent Workspaces & Desktop Wrappers
        ("t3-code", r"t3[-_ ]?code|\bt3chat\b"),
        ("aionui", r"\baionui\b"),
        ("craft-agents", r"craft[-_ ]?agents"),
        ("openwork", r"open[-_ ]?work"),
        ("vibe-kanban", r"vibe[-_ ]?kanban"),
        ("conductor", r"conductor\.build|(?:^|[\s/])conductor(?:$|[/\s])"),
        ("superset", r"superset\.sh|(?:^|[\s/])superset(?:$|[/\s])"),
        ("claudia", r"\bclaudia\b"),
        ("opcode", r"\bopcode\b"),
        ("openchamber", r"open[-_ ]?chamber"),
        ("codepilot", r"code[-_ ]?pilot"),
        ("cloudcli", r"cloud[-_ ]?cli"),
        ("cmux", r"\bcmux\b"),
        ("emdash", r"\bemdash\b"),
        ("nimbalyst", r"\bnimbalyst\b"),
        ("acpx", r"\bacpx\b"),
        ("nori-cli", r"nori[-_ ]?cli"),
        ("crystal", r"stravu|(?:^|[\s/])crystal(?:$|[/\s])"),
        ("hydra", r"(?:^|[\s/])hydra(?:$|[/\s])"),
        ("toad", r"(?:^|[\s/])toad(?:$|[/\s])"),
        ("happy", r"happy\.engineering|(?:^|[\s/])happy(?:[-_ ]?(?:cli|coder|agent))?(?:$|[/\s])"),
        ("mux", r"(?:^|[\s/])mux(?:$|[/\s])"),
        ("diff", r"(?:^|[\s/])diff(?:[-_ ]?app|[-_ ]?ide)?(?:$|[/\s])"),
        # Autonomous / General Agents
        ("hermes-agent", r"hermes[-_ ]?agent"),
        ("nanobot", r"\bnanobot\b"),
        ("letta", r"\bletta\b"),
        ("chatgpt-agent", r"chatgpt[-_ ]?agent"),
        ("manus", r"\bmanus\b"),
        ("genspark", r"\bgenspark\b"),
        ("open-interpreter", r"open[-_ ]?interpreter"),
        ("agent-zero", r"agent[-_ ]?zero"),
        ("autogpt", r"auto[-_ ]?gpt"),
        ("babyagi", r"baby[-_ ]?agi"),
        ("lindy", r"\blindy\b"),
        ("multion", r"\bmultion\b"),
        ("skyvern", r"\bskyvern\b"),
        ("browser-use", r"browser[-_ ]?use"),
        # App Builders & Workflows (before shorter IDE matches like replit)
        ("open-lovable", r"open[-_ ]?lovable"),
        ("lovable", r"\blovable\b"),
        ("bolt-new", r"bolt\.new|bolt[-_ ]?new|\bbolt\.diy\b"),
        ("replit-agent", r"replit[-_ ]?agent"),
        ("firebase-studio", r"firebase[-_ ]?studio"),
        ("figma-make", r"figma[-_ ]?make"),
        ("base44", r"\bbase44\b"),
        ("dyad", r"\bdyad\b"),
        ("tempo", r"tempo\.(?:new|build)|(?:^|[\s/])tempo(?:[-_ ]?labs)?(?:$|[/\s])"),
        ("emergent", r"emergent\.sh|(?:^|[\s/])emergent(?:$|[/\s])"),
        ("mocha", r"getmocha\.com|(?:^|[\s/])mocha(?:$|[/\s])"),
        ("dify", r"\bdify\b"),
        ("n8n", r"\bn8n\b"),
        ("flowise", r"\bflowise\b"),
        ("langflow", r"\blangflow\b"),
        ("v0", r"\bv0\.(?:dev|app)\b|(?:^|[\s/])v0(?:[-_ ]?(?:cli|agent))?(?:$|[/\s])"),
        # IDEs & Editor Extensions
        ("cursor", r"\bcursor\b"),
        ("windsurf", r"\bwindsurf\b|codeium"),
        ("kiro", r"(?:^|[\s/])kiro(?:[-_ ]?(?:cli|ide))?(?:$|[/\s])|kiro\.dev"),
        ("zed", r"(?:^|[\s/])zed(?:$|[/\s])|zed\.dev"),
        ("android-studio", r"android[-_ ]?studio"),
        ("visual-studio", r"visual[-_ ]?studio(?!\s*code)"),
        ("vscode", r"vs[-_ ]?code|visual[-_ ]?studio[-_ ]?code"),
        ("jetbrains", r"jetbrains|intellij|pycharm|webstorm|goland|clion|rider|phpstorm"),
        ("replit", r"\breplit\b"),
        ("void", r"\bvoid[-_ ]?(?:editor|ide)\b|voideditor"),
        ("pearai", r"\bpear[-_ ]?ai\b"),
        ("theia", r"\btheia\b"),
        ("positron", r"\bpositron\b"),
        ("xcode", r"\bxcode\b"),
        ("neovim", r"\bneovim\b|\bnvim\b|avante\.nvim|codecompanion\.nvim"),
        ("continue", r"continue\.dev|(?:^|[\s/])continue(?:[-_ ]?dev)?(?:$|[/\s])"),
        ("tabnine", r"\btabnine\b"),
        ("cody", r"\bcody\b|sourcegraph"),
        ("codegeex", r"codegeex"),
        # Desktop & Web Chat Clients
        ("cherry-studio", r"cherry[-_ ]?studio|cherry-ai\.com"),
        ("chatbox", r"\bchatbox\b"),
        ("lobehub", r"lobe[-_ ]?(?:hub|chat)"),
        ("open-webui", r"open[-_ ]?webui"),
        ("nextchat", r"next[-_ ]?chat|chatgpt[-_ ]?next[-_ ]?web"),
        ("librechat", r"libre[-_ ]?chat"),
        ("anythingllm", r"anything[-_ ]?llm"),
        ("lm-studio", r"lm[-_ ]?studio"),
        ("ollama", r"\bollama\b"),
        ("msty", r"\bmsty\b"),
        ("typingmind", r"typing[-_ ]?mind"),
        ("chatwise", r"chat[-_ ]?wise"),
        ("chatall", r"chat[-_ ]?all"),
        ("boltai", r"\bbolt[-_ ]?ai\b"),
        ("mindmac", r"mind[-_ ]?mac"),
        ("enchanted", r"\benchanted\b"),
        ("pal-chat", r"pal[-_ ]?chat"),
        ("rikkahub", r"rikka[-_ ]?hub"),
        ("kelivo", r"\bkelivo\b"),
        ("sillytavern", r"silly[-_ ]?tavern"),
        ("page-assist", r"page[-_ ]?assist"),
        ("jan", r"(?:^|[\s/])jan(?:[-_ ]?(?:ai|app|desktop))?(?:$|[/\s])|jan\.ai"),
        ("kimi", r"\bkimi\b"),
        ("chatgpt", r"\bchatgpt\b"),
        ("claude", r"\bclaude\b"),
        ("gemini", r"\bgemini\b"),
        ("perplexity", r"\bperplexity\b"),
        ("poe", r"\bpoe\.com\b|(?:^|[\s/])poe(?:$|[/\s])"),
        ("monica", r"\bmonica(?:\.im)?\b"),
    )
)

# Generic SDK / HTTP caller fallbacks (checked only after all specific clients)
_GENERIC_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (cid, re.compile(pat, re.I))
    for cid, pat in (
        ("openai-sdk", r"openai[/\-_ ]?(?:js|ts|python|go|java|dotnet|ruby|node|sdk)|\basyncopenai\b"),
        ("anthropic-sdk", r"anthropic[/\-_ ]?(?:js|ts|python|go|java|sdk|typescript)"),
        ("curl", r"\bcurl(?:/|\b)"),
        ("python", r"python[-_ /]?(?:httpx|requests|urllib)|aiohttp|httpx/"),
        ("nodejs", r"\bundici\b|\baxios\b|node[-_ ]?fetch|\bgot/|\bbun/|\bdeno/|\bnode(?:/|\b)"),
        ("browser", r"mozilla/5\.0.*(?:chrome|safari|firefox|edg|webkit|gecko)"),
    )
)

_VER_RE = re.compile(r"(\d+\.\d+(?:\.\d+)?(?:-[a-z0-9.]+)?)", re.I)


def _sanitize_value(value: Any, limit: int = 200) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    text = _INLINE_SECRET_RE.sub("[redacted]", text)
    return text[:limit]


def _sanitize_url(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if parts.scheme in ("http", "https") and parts.hostname:
            port = f":{parts.port}" if parts.port and parts.port not in (80, 443) else ""
            path = (parts.path or "").rstrip("/")
            clean = f"{parts.scheme}://{parts.hostname}{port}{path}"
            return clean[:200]
    except ValueError:
        pass
    return _sanitize_value(raw.split("?", 1)[0].split("#", 1)[0], 200)


def _extract_version(text: str) -> str:
    m = _VER_RE.search(text or "")
    return m.group(1)[:32] if m else ""


def _fallback_name(meta: Mapping[str, Any]) -> str:
    for key in ("x-title", "x-client-name", "x-app-name", "x-application-name", "x-client", "originator"):
        val = str(meta.get(key) or "").strip()
        if val:
            return val[:64]
    ua = str(meta.get("user-agent") or "").strip()
    if not ua:
        return ""
    # Take first product token before space/paren/slash
    token = ua.split(" ", 1)[0].split("(", 1)[0].strip()
    prod = token.split("/", 1)[0].strip()
    if prod and prod.lower() not in ("mozilla", "http", "client"):
        return prod[:64]
    return ua[:64]


def detect_client(meta: Mapping[str, Any] | None) -> dict[str, str]:
    """Identify canonical client {id, name, version} from sanitized client metadata."""
    if not isinstance(meta, Mapping):
        return {"id": "", "name": "", "version": ""}

    # 1) High-confidence explicit app-specific headers
    if meta.get("x-opencode-client"):
        return {
            "id": "opencode",
            "name": CLIENT_NAMES["opencode"],
            "version": _extract_version(str(meta.get("user-agent") or meta.get("x-opencode-client") or "")),
        }
    if meta.get("x-codex-client"):
        return {
            "id": "codex",
            "name": CLIENT_NAMES["codex"],
            "version": _extract_version(str(meta.get("user-agent") or meta.get("x-codex-client") or "")),
        }
    if meta.get("x-cursor-client-version"):
        return {
            "id": "cursor",
            "name": CLIENT_NAMES["cursor"],
            "version": _sanitize_value(meta.get("x-cursor-client-version"), 32),
        }

    # Combine identity signals in priority order: explicit title/client headers -> referer/origin -> user-agent
    explicit_signals = " ".join(
        str(meta.get(k) or "")
        for k in (
            "x-title",
            "x-client-name",
            "x-app-name",
            "x-application-name",
            "x-client",
            "x-ide-name",
            "originator",
            "anthropic-client",
            "x-stainless-client",
            "x-goog-api-client",
        )
        if meta.get(k)
    )
    url_signals = " ".join(
        str(meta.get(k) or "") for k in ("http-referer", "referer", "origin") if meta.get(k)
    )
    ua = str(meta.get("user-agent") or "")
    version_src = str(meta.get("x-client-version") or ua or explicit_signals)

    for haystack in (explicit_signals, url_signals, ua):
        if not haystack:
            continue
        for cid, pattern in _SPECIFIC_RULES:
            if pattern.search(haystack):
                return {"id": cid, "name": CLIENT_NAMES[cid], "version": _extract_version(version_src)}

    # Check stainless SDK headers / generic user-agent fallbacks
    sdk_hint = " ".join(
        str(meta.get(k) or "") for k in ("user-agent", "x-stainless-lang", "x-stainless-package-version") if meta.get(k)
    )
    for cid, pattern in _GENERIC_RULES:
        if pattern.search(sdk_hint):
            return {"id": cid, "name": CLIENT_NAMES[cid], "version": _extract_version(version_src)}

    # Unrecognized client: still return clean display name if UA or title is present
    fallback = _fallback_name(meta)
    return {"id": "", "name": fallback, "version": _extract_version(version_src) if fallback else ""}


def extract_client(request: Any) -> dict[str, Any]:
    """Build sanitized, non-secret client snapshot from a FastAPI/Starlette Request."""
    headers = getattr(request, "headers", None) or {}
    out: dict[str, Any] = {}
    for name in SAFE_HEADERS:
        val = headers.get(name)
        if val:
            limit = 512 if name == "user-agent" else 200
            clean = _sanitize_value(val, limit)
            if clean:
                out[name] = clean
    for name in URL_HEADERS:
        val = headers.get(name)
        if val:
            clean = _sanitize_url(val)
            if clean:
                out[name] = clean
    method = getattr(request, "method", None)
    if method:
        out["method"] = str(method)[:16]
    scope = getattr(request, "scope", None) or {}
    http_ver = scope.get("http_version")
    if http_ver:
        out["http"] = str(http_ver)[:16]

    detected = detect_client(out)
    if detected["id"]:
        out["id"] = detected["id"]
    if detected["name"]:
        out["name"] = detected["name"]
    if detected["version"]:
        out["version"] = detected["version"]
    return out


def enrich_client_view(raw_client: Any) -> dict[str, Any]:
    """Normalize a stored client dict (re-detecting if canonical id wasn't saved yet)."""
    if not isinstance(raw_client, dict) or not raw_client:
        return {}
    info = dict(raw_client)
    if not info.get("id") or not info.get("name"):
        detected = detect_client(info)
        if not info.get("id") and detected["id"]:
            info["id"] = detected["id"]
        if not info.get("name") and detected["name"]:
            info["name"] = detected["name"]
        if not info.get("version") and detected["version"]:
            info["version"] = detected["version"]
    return info
