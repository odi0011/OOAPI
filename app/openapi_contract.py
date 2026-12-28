"""OpenAPI enrichment for the panel API and dynamic four-protocol gateway.

Runtime documentation endpoints stay disabled in ``app.main``. This module only
enriches the schema produced by ``app.openapi()`` for contract tests, local
tooling and offline docs. It adds stable tags/summaries, additive error
response declarations and the dynamic ``/v1`` protocol routes that are
dispatched by the catch-all handler instead of FastAPI route decorators.
"""

from __future__ import annotations

from typing import Any

from fastapi.openapi.utils import get_openapi

from .gateway_errors import public_error
from .gateway_protocols import format_protocol_error

TAGS: list[dict[str, str]] = [
    {"name": "Auth", "description": "登录、注册、会话与第三方 OAuth。"},
    {"name": "Accounts", "description": "上游账户管理、测试、登录与手动操作。"},
    {"name": "Hosting", "description": "账户托管申请、审核、收益与冲正。"},
    {"name": "Keys", "description": "个人 API Key、分组、模型与测试。"},
    {"name": "Overview", "description": "面板总览、状态、日志与健康检查。"},
    {"name": "Notices", "description": "站内通知与全局公告。"},
    {"name": "Redeem", "description": "OD币兑换码、兑换记录与余额调整。"},
    {"name": "Admin", "description": "用户、权限、系统设置、分组与模型定价管理。"},
    {"name": "Community", "description": "社区牌桌功能（与网关计费隔离）。"},
    {"name": "Dot MCP", "description": "Dot 模型 MCP 接入协议。"},
    {"name": "Gateway", "description": "统一 AI 网关动态 API（默认前缀 /v1，可在系统设置中调整）。"},
    {"name": "Gateway OpenAI", "description": "OpenAI Chat / Responses / Images 兼容协议。"},
    {"name": "Gateway Anthropic", "description": "Anthropic Claude Messages 协议。"},
    {"name": "Gateway Gemini", "description": "Google Gemini generateContent 协议。"},
    {"name": "Gateway Plain", "description": "ODAI 纯文本对话协议。"},
]

# Core paths that must remain present in the generated contract schema.
CORE_PATHS: dict[str, set[str]] = {
    "/api/auth/me": {"get"},
    "/api/auth/login": {"post"},
    "/api/auth/register": {"post"},
    "/api/auth/logout": {"post"},
    "/api/auth/sessions": {"get"},
    "/api/auth/profile": {"patch"},
    "/api/auth/send-code": {"post"},
    "/api/hosting": {"get"},
    "/api/hosting/action": {"post"},
    "/api/hosting/batch": {"post"},
    "/api/hosting/policy": {"get", "put"},
    "/api/hosting/earnings": {"get"},
    "/api/hosting/earnings/forecast": {"get"},
    "/api/hosting/earnings/advice": {"get"},
    "/api/hosting/earnings/insights": {"get"},
    "/api/hosting/review-sla": {"get"},
    "/api/hosting/{aid}/quality": {"get"},
    "/api/hosting/{aid}/guidance": {"get"},
    "/api/hosting/{aid}/quota": {"post"},
    "/api/hosting/{aid}/runs": {"get"},
    "/api/hosting/ledger/{ledger_id}/refund": {"post"},
    "/api/my/keys": {"get", "post"},
    "/api/my/keys/{key_id}": {"patch", "delete"},
    "/api/my/keys/{key_id}/copy": {"post"},
    "/api/keys/{key_id}/models": {"get"},
    "/api/keys/{key_id}/test/chat": {"post"},
    "/api/keys/{key_id}/test/image": {"post"},
    "/api/my/usage": {"get"},
    "/api/my/groups": {"get"},
    "/api/overview": {"get"},
    "/api/notices": {"get", "post"},
    "/api/notices/read-all": {"post"},
    "/api/notices/read/{notice_id}": {"post"},
    "/api/notices/{notice_id}": {"delete"},
    "/api/redeem": {"post"},
    "/api/redeem/my-logs": {"get"},
    "/api/admin/redeem-codes": {"get", "post"},
    "/api/admin/redeem-codes/batch-action": {"post"},
    "/api/admin/redeem-codes/{code_id}": {"patch", "delete"},
    "/api/admin/users/{user_id}/balance": {"post"},
    "/api/users": {"get"},
    "/api/users/batch": {"post"},
    "/api/users/{user_id}": {"patch"},
    "/api/admin/logs": {"get"},
    "/api/admin/logs/{log_id}/trace": {"get"},
    "/api/settings": {"get", "put"},
    "/healthz": {"get"},
    # Dynamic gateway endpoints added below.
    "/v1/chat/completions": {"post"},
    "/v1/responses": {"post"},
    "/v1/responses/compact": {"post"},
    "/v1/messages": {"post"},
    "/v1/chat": {"post"},
    "/v1/models": {"get"},
    "/v1/images/generations": {"post"},
    "/v1beta/models/{model}:generateContent": {"post"},
    "/v1beta/models/{model}:streamGenerateContent": {"post"},
}

CORE_SUMMARIES: dict[tuple[str, str], str] = {
    # Auth
    ("GET", "/api/auth/me"): "获取当前登录态与认证配置",
    ("POST", "/api/auth/send-code"): "发送注册邮箱验证码",
    ("POST", "/api/auth/register"): "注册账号",
    ("PATCH", "/api/auth/profile"): "更新个人资料或密码",
    ("POST", "/api/auth/login"): "账号密码登录",
    ("POST", "/api/auth/logout"): "退出登录",
    ("GET", "/api/auth/sessions"): "列出登录会话",
    ("DELETE", "/api/auth/sessions/{session_id}"): "撤销指定登录会话",
    ("POST", "/api/auth/sessions/revoke-others"): "撤销其他登录会话",
    ("POST", "/api/auth/audit-notice"): "确认内容审计通知",
    ("GET", "/api/auth/oauth/{provider}/start"): "开始第三方 OAuth 登录",
    ("GET", "/api/auth/oauth/{provider}/callback"): "第三方 OAuth 回调",
    ("POST", "/api/auth/login/send-code"): "发送邮箱登录验证码",
    ("POST", "/api/auth/login/email"): "邮箱验证码登录",
    # Hosting
    ("GET", "/api/hosting"): "查询托管账户与收益概览",
    ("POST", "/api/hosting/action"): "执行托管审核或状态操作",
    ("POST", "/api/hosting/batch"): "批量修改托管账户",
    ("GET", "/api/hosting/{aid}/runs"): "查询托管账户运行记录",
    ("POST", "/api/hosting/{aid}/quota"): "刷新托管账户额度",
    ("GET", "/api/hosting/earnings"): "查询号主托管收益",
    ("GET", "/api/hosting/earnings/forecast"): "查询号主收益预测",
    ("GET", "/api/hosting/earnings/advice"): "查询号主预算建议",
    ("GET", "/api/hosting/earnings/insights"): "查询号主收益预测与预算建议",
    ("GET", "/api/hosting/review-sla"): "查询审核队列 SLA 统计",
    ("GET", "/api/hosting/{aid}/quality"): "查询托管账户质量分解释",
    ("GET", "/api/hosting/{aid}/guidance"): "查询降权账户恢复引导",
    ("GET", "/api/hosting/earnings/admin"): "查询平台托管收益",
    ("GET", "/api/hosting/policy"): "读取托管政策",
    ("PUT", "/api/hosting/policy"): "更新托管政策",
    ("POST", "/api/hosting/ledger/{ledger_id}/refund"): "冲正托管收益",
    # Keys
    ("GET", "/api/my/keys"): "列出我的 API Key",
    ("POST", "/api/my/keys"): "创建 API Key",
    ("POST", "/api/my/keys/{key_id}/copy"): "复制 API Key 明文",
    ("PATCH", "/api/my/keys/{key_id}"): "修改 API Key",
    ("DELETE", "/api/my/keys/{key_id}"): "删除 API Key",
    ("GET", "/api/my/usage"): "查询我的调用日志",
    ("GET", "/api/my/groups"): "查询可用分组",
    ("GET", "/api/my/group-cards"): "查询分组卡片与模型",
    ("GET", "/api/keys/{key_id}/models"): "查询 Key 可用模型",
    ("POST", "/api/keys/{key_id}/test/chat"): "测试 Key 对话",
    ("POST", "/api/keys/{key_id}/test/image"): "测试 Key 生图",
    ("PUT", "/api/my/keys/{key_id}/price-prefs"): "更新 Key 模型路线偏好",
    ("GET", "/api/groups/{group_id}/model-pricing"): "查询分组模型计价",
    # Overview
    ("GET", "/api/overview"): "获取面板总览",
    ("GET", "/api/me/summary"): "获取个人中心汇总",
    ("GET", "/api/status"): "获取运行状态",
    ("GET", "/api/logs/facets"): "获取日志筛选项",
    ("GET", "/api/logs/today"): "获取今日用量",
    ("GET", "/api/logs/milestone"): "获取 Token 里程碑",
    ("GET", "/api/logs/my"): "查询我的审计与调用日志",
    ("GET", "/healthz"): "健康检查",
    # Notices
    ("GET", "/api/notices"): "获取通知列表",
    ("POST", "/api/notices"): "发布全局公告",
    ("POST", "/api/notices/read-all"): "全部标记已读",
    ("POST", "/api/notices/read/{notice_id}"): "标记通知已读",
    ("DELETE", "/api/notices/{notice_id}"): "删除公告",
    # Redeem
    ("POST", "/api/redeem"): "兑换兑换码",
    ("GET", "/api/redeem/my-logs"): "查询我的兑换记录",
    ("GET", "/api/admin/redeem-codes"): "查询兑换码列表",
    ("POST", "/api/admin/redeem-codes"): "批量生成兑换码",
    ("POST", "/api/admin/redeem-codes/batch-action"): "批量操作兑换码",
    ("PATCH", "/api/admin/redeem-codes/{code_id}"): "更新兑换码",
    ("DELETE", "/api/admin/redeem-codes/{code_id}"): "删除兑换码",
    ("POST", "/api/admin/users/{user_id}/balance"): "调整用户余额",
    # Admin
    ("GET", "/api/users"): "列出用户",
    ("POST", "/api/users/batch"): "批量更新用户",
    ("PATCH", "/api/users/{user_id}"): "更新用户权限或状态",
    ("GET", "/api/settings"): "读取系统设置",
    ("PUT", "/api/settings"): "更新系统设置",
    ("GET", "/api/settings/history"): "查询设置历史",
    ("POST", "/api/settings/history/{history_id}/rollback"): "回滚系统设置",
    ("POST", "/api/settings/smtp/test"): "测试 SMTP 配置",
    ("GET", "/api/admin/logs"): "查询全局审计与调用日志",
    ("GET", "/api/admin/logs/{log_id}/trace"): "查看调用链路",
    ("GET", "/api/admin/data-retention"): "查询数据保留报告",
    ("GET", "/api/groups"): "列出分组",
    ("POST", "/api/groups"): "创建分组",
    ("PATCH", "/api/groups/{group_id}"): "更新分组",
    ("DELETE", "/api/groups/{group_id}"): "删除分组",
    ("GET", "/api/pricing"): "查询模型定价",
    ("PUT", "/api/pricing/{model_id}"): "更新模型定价覆盖",
    ("DELETE", "/api/pricing/{model_id}"): "删除模型定价覆盖",
    ("POST", "/api/pricing/sync"): "同步官方定价",
    ("GET", "/api/pricing/adapters"): "查询模型适配目录",
    ("GET", "/api/route-checks"): "查询路由检查矩阵",
    ("POST", "/api/route-checks"): "执行路由检查",
    ("GET", "/api/gateway/logs"): "查询网关日志与健康",
    ("GET", "/api/gateway/health-summary"): "查询网关健康汇总",
    ("GET", "/api/accounts/{account_id}/billing"): "查询账户计费规则",
    ("PUT", "/api/accounts/{account_id}/billing"): "更新账户计费规则",
    ("POST", "/api/accounts/{account_id}/approve"): "审核通过待审核账户",
    ("POST", "/api/accounts/{account_id}/reject"): "驳回待审核账户",
    ("GET", "/api/accounts/{account_id}"): "查询账户详情",
    ("POST", "/api/accounts"): "添加账户",
    ("PATCH", "/api/accounts/{account_id}"): "编辑账户",
    ("DELETE", "/api/accounts/{account_id}"): "删除账户",
}

# Endpoints that may be called without a panel session.
PUBLIC_PATHS = frozenset({
    "/healthz",
    "/api/auth/me",
    "/api/auth/send-code",
    "/api/auth/register",
    "/api/auth/login",
    "/api/auth/login/send-code",
    "/api/auth/login/email",
    "/api/auth/oauth/{provider}/start",
    "/api/auth/oauth/{provider}/callback",
})

GATEWAY_SPECS: list[dict[str, Any]] = [
    {
        "path": "/v1/chat/completions",
        "method": "post",
        "protocol": "openai",
        "tag": "Gateway OpenAI",
        "operation_id": "gateway_openai_chat_completions",
        "summary": "OpenAI Chat Completions 兼容接口",
        "description": "支持 stream=true 的 SSE 流式返回；错误使用 OpenAI error 对象。",
        "request_example": {
            "model": "deepseek-chat",
            "messages": [{"role": "user", "content": "hello"}],
        },
        "success": "OpenAI Chat Completions 响应或 SSE 流",
    },
    {
        "path": "/v1/responses",
        "method": "post",
        "protocol": "openai_responses",
        "tag": "Gateway OpenAI",
        "operation_id": "gateway_openai_responses",
        "summary": "OpenAI Responses 兼容接口",
        "description": "支持 stream=true 的 Responses SSE 事件流；错误使用 OpenAI error 对象。",
        "request_example": {"model": "deepseek-chat", "input": "hello"},
        "success": "OpenAI Responses 响应或 SSE 事件流",
    },
    {
        "path": "/v1/responses/compact",
        "method": "post",
        "protocol": "openai_responses",
        "tag": "Gateway OpenAI",
        "operation_id": "gateway_openai_responses_compact",
        "summary": "OpenAI Responses 上下文压缩接口",
        "description": "生成上下文压缩包；错误使用 OpenAI error 对象。",
        "request_example": {
            "model": "deepseek-chat",
            "input": [{"role": "user", "content": "summarize"}],
        },
        "success": "OpenAI Responses compact 响应",
    },
    {
        "path": "/v1/messages",
        "method": "post",
        "protocol": "claude",
        "tag": "Gateway Anthropic",
        "operation_id": "gateway_anthropic_messages",
        "summary": "Anthropic Messages 兼容接口",
        "description": "支持 stream=true 的 Anthropic SSE 事件流；错误使用 {type:error,error:{type,message}}。",
        "request_example": {
            "model": "claude-sonnet-4-5",
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": "hello"}],
        },
        "success": "Anthropic Messages 响应或 SSE 事件流",
    },
    {
        "path": "/v1/chat",
        "method": "post",
        "protocol": "plain",
        "tag": "Gateway Plain",
        "operation_id": "gateway_plain_chat",
        "summary": "ODAI Plain 纯文本对话接口",
        "description": "简化文本对话协议；错误使用 OpenAI error 对象形状。",
        "request_example": {"model": "deepseek-chat", "prompt": "hello"},
        "success": "Plain chat 响应或 SSE 流",
    },
    {
        "path": "/v1/models",
        "method": "get",
        "protocol": "openai",
        "tag": "Gateway OpenAI",
        "operation_id": "gateway_list_models",
        "summary": "列出网关可用模型",
        "description": "按当前 API Key 与分组可见范围返回模型列表。",
        "request_example": None,
        "success": "OpenAI /models 列表",
    },
    {
        "path": "/v1/images/generations",
        "method": "post",
        "protocol": "openai",
        "tag": "Gateway OpenAI",
        "operation_id": "gateway_openai_images_generations",
        "summary": "OpenAI Images 生图接口",
        "description": "仅支持非流式单张 PNG 并返回 b64_json；错误使用 OpenAI error 对象。",
        "request_example": {
            "model": "gpt-image-1",
            "prompt": "a red circle",
            "size": "1024x1024",
        },
        "success": "OpenAI Images 响应",
    },
    {
        "path": "/v1beta/models/{model}:generateContent",
        "method": "post",
        "protocol": "gemini",
        "tag": "Gateway Gemini",
        "operation_id": "gateway_gemini_generate_content",
        "summary": "Gemini generateContent 兼容接口",
        "description": "支持路径参数 model 与 ?key= 鉴权；错误使用 Gemini error 对象。",
        "request_example": {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
        },
        "success": "Gemini generateContent 响应",
    },
    {
        "path": "/v1beta/models/{model}:streamGenerateContent",
        "method": "post",
        "protocol": "gemini",
        "tag": "Gateway Gemini",
        "operation_id": "gateway_gemini_stream_generate_content",
        "summary": "Gemini streamGenerateContent 兼容接口",
        "description": "返回 Gemini SSE 流；错误使用 Gemini error 对象。",
        "request_example": {
            "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
        },
        "success": "Gemini streamGenerateContent SSE 流",
    },
]

GATEWAY_ERROR_STATUSES: list[tuple[int, str, str]] = [
    (400, "invalid_json", "请求参数不匹配"),
    (401, "missing_api_key", "缺少或无效的 API Key"),
    (402, "insufficient_balance", "余额或额度不足"),
    (403, "key_disabled", "Key/分组/模型权限拒绝"),
    (404, "not_found", "资源或模型不存在"),
    (413, "request_too_large", "请求体过大"),
    (422, "incomplete_response", "上游响应不完整"),
    (429, "quota_exceeded", "触发限流或额度限制"),
    (502, "upstream_error", "上游响应异常"),
    (503, "gateway_disabled", "网关或分组成员不可用"),
    (504, "upstream_timeout", "上游超时"),
]


def _tag_for(path: str) -> str:
    if path.startswith("/api/hosting"):
        return "Hosting"
    if path.startswith("/api/notices"):
        return "Notices"
    if path.startswith("/api/redeem") or path.startswith("/api/admin/redeem-codes") or path.startswith("/api/admin/users/"):
        return "Redeem"
    if path.startswith("/api/auth") or path.startswith("/api/login"):
        return "Auth"
    if (path.startswith("/api/my/keys") or path.startswith("/api/keys")
            or path.startswith("/api/my/usage") or path.startswith("/api/my/groups")
            or path.startswith("/api/my/group-cards") or path.startswith("/api/groups/{group_id}/model-pricing")):
        return "Keys"
    if path.startswith("/api/community"):
        return "Community"
    if path.startswith("/dot"):
        return "Dot MCP"
    if path.startswith("/api/admin") or path.startswith("/api/users") or path.startswith("/api/settings") \
            or path.startswith("/api/groups") or path.startswith("/api/pricing") or path.startswith("/api/route-checks") \
            or path.startswith("/api/gateway"):
        return "Admin"
    if path.startswith("/api/accounts") or path.startswith("/api/actions") or path.startswith("/api/runs") \
            or path.startswith("/api/test-"):
        return "Accounts"
    if path in ("/healthz", "/api/overview", "/api/me/summary", "/api/status") or path.startswith("/api/logs"):
        return "Overview"
    if path.startswith("/api/"):
        return "Admin"
    return "Overview"


REQUEST_ID_HEADER = {
    "description": "本次请求的关联 ID，与响应体 request_id 一致。",
    "schema": {"type": "string"},
}


def _error_example(status: int, detail: Any, message: str | None = None) -> dict[str, Any]:
    return {
        "detail": detail,
        "code": {
            400: "invalid_request",
            401: "unauthorized",
            403: "forbidden",
            404: "not_found",
            409: "conflict",
            413: "payload_too_large",
            422: "validation_error",
            429: "rate_limited",
            502: "bad_gateway",
            503: "service_unavailable",
        }.get(status, f"http_{status}"),
        "message": message if message is not None else (
            detail if isinstance(detail, str) else "请求失败"
        ),
        "request_id": "req_0123456789abcdef",
    }


def _internal_error_response(description: str, example: dict[str, Any], *, extra_examples: dict[str, Any] | None = None) -> dict[str, Any]:
    media: dict[str, Any] = {
        "schema": {"$ref": "#/components/schemas/InternalErrorResponse"},
        "example": example,
    }
    if extra_examples:
        media["examples"] = extra_examples
    return {
        "description": description,
        "headers": {"X-ODAI-Request-Id": REQUEST_ID_HEADER},
        "content": {"application/json": media},
    }


def _add_internal_error_responses(op: dict[str, Any], path: str, method: str) -> None:
    responses = op.setdefault("responses", {})
    public = path in PUBLIC_PATHS
    validation_example = [{"loc": ["body", "username"], "type": "missing", "msg": "Field required"}]
    responses.setdefault("400", _internal_error_response(
        "请求参数或业务状态无效（detail 字符串/对象保持不变，code 稳定为 invalid_request）。",
        _error_example(400, "请求参数无效", "请求参数无效"),
    ))
    if not public:
        responses["401"] = _internal_error_response(
            "未登录或会话无效（保留 detail 与 X-ODAI-Session 头，code=unauthorized）。",
            _error_example(401, "请先登录", "请先登录"),
        )
        responses["403"] = _internal_error_response(
            "权限不足、仅超管可操作或跨站请求被拒绝（detail 保持原文本，code=forbidden）。",
            _error_example(403, "无权执行此操作", "无权执行此操作"),
        )
    if "{" in path:
        responses["404"] = _internal_error_response(
            "目标资源不存在或无权访问（detail 保持原文本，code=not_found）。",
            _error_example(404, "请求的资源不存在", "请求的资源不存在"),
        )
    responses["422"] = _internal_error_response(
        "请求校验失败或业务校验失败；detail 保留 FastAPI 校验数组或业务字符串。",
        _error_example(422, validation_example, "Field required"),
        extra_examples={
            "validation": {
                "summary": "FastAPI 字段校验失败",
                "value": _error_example(422, validation_example, "Field required"),
            },
            "domain": {
                "summary": "业务校验失败",
                "value": {
                    "detail": "请选择托管账户",
                    "code": "validation_error",
                    "message": "请选择托管账户",
                    "request_id": "req_0123456789abcdef",
                },
            },
        },
    )
    responses["429"] = _internal_error_response(
        "触发登录/注册/兑换/接口频率限制；保留 Retry-After 头。",
        _error_example(429, "操作过于频繁，请在 60 秒后重试", "操作过于频繁，请在 60 秒后重试"),
    )
    responses["429"]["headers"]["Retry-After"] = {
        "description": "建议等待秒数。",
        "schema": {"type": "integer"},
    }


def _gateway_error_response(protocol: str, status: int, code_hint: str, description: str) -> dict[str, Any]:
    status, code, message = public_error(status, code_hint)
    example = format_protocol_error(protocol, message, status_code=status, code=code)
    return {
        "description": description,
        "headers": {"X-ODAI-Request-Id": REQUEST_ID_HEADER},
        "content": {
            "application/json": {
                "schema": {"$ref": _gateway_schema_ref(protocol)},
                "example": example,
            }
        },
    }


def _gateway_schema_ref(protocol: str) -> str:
    if protocol == "claude":
        return "#/components/schemas/ClaudeErrorResponse"
    if protocol == "gemini":
        return "#/components/schemas/GeminiErrorResponse"
    return "#/components/schemas/OpenAIErrorResponse"


def _gateway_operation(spec: dict[str, Any]) -> dict[str, Any]:
    protocol = spec["protocol"]
    method = spec["method"]
    path = spec["path"]
    tag = spec["tag"]
    responses: dict[str, Any] = {
        "200": {
            "description": spec["success"],
            "headers": {
                "X-ODAI-Request-Id": REQUEST_ID_HEADER,
                "X-ODAI-Protocol": {"description": "本次请求使用的协议标识。", "schema": {"type": "string"}},
            },
            "content": {
                "application/json": {
                    "schema": {"type": "object", "additionalProperties": True},
                },
                "text/event-stream": {
                    "schema": {"type": "string"},
                },
            },
        }
    }
    for status, code_hint, description in GATEWAY_ERROR_STATUSES:
        responses[str(status)] = _gateway_error_response(protocol, status, code_hint, description)
    op: dict[str, Any] = {
        "tags": ["Gateway", tag],
        "summary": spec["summary"],
        "description": spec["description"],
        "operationId": spec["operation_id"],
        "responses": responses,
    }
    if spec.get("request_example") is not None:
        op["requestBody"] = {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"type": "object", "additionalProperties": True},
                    "example": spec["request_example"],
                }
            },
        }
    if path.startswith("/v1beta/models/{"):
        op["parameters"] = [
            {
                "name": "model",
                "in": "path",
                "required": True,
                "schema": {"type": "string"},
                "description": "模型 ID（支持 models/ 前缀或裸模型名）。",
            },
            {
                "name": "key",
                "in": "query",
                "required": False,
                "schema": {"type": "string"},
                "description": "Gemini 兼容查询参数 API Key（也可用 x-goog-api-key 头）。",
            },
        ]
    if protocol == "gemini":
        op["security"] = [{"GeminiApiKey": []}, {"ODAIKeyHeader": []}]
    else:
        op["security"] = [{"ODAIKeyBearer": []}, {"ODAIKeyHeader": []}]
    return op


def _components_schemas() -> dict[str, Any]:
    string_or_object = {
        "anyOf": [
            {"type": "string"},
            {"type": "object", "additionalProperties": True},
            {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "loc": {"type": "array", "items": {}},
                        "type": {"type": "string"},
                        "msg": {"type": "string"},
                    },
                },
            },
        ],
        "description": "兼容旧客户端的 detail 字段，形状保持原有字符串/对象/校验数组不变。",
    }
    return {
        "InternalErrorResponse": {
            "type": "object",
            "required": ["detail", "code", "message"],
            "properties": {
                "detail": string_or_object,
                "code": {"type": "string", "description": "稳定的内部 API 错误码。", "example": "not_found"},
                "message": {"type": "string", "description": "可直接展示的错误消息。", "example": "账户不存在"},
                "request_id": {"type": "string", "description": "请求关联 ID。", "example": "req_0123456789abcdef"},
            },
            "additionalProperties": True,
        },
        "OpenAIErrorResponse": {
            "type": "object",
            "required": ["error"],
            "properties": {
                "error": {
                    "type": "object",
                    "required": ["message", "type", "code"],
                    "properties": {
                        "message": {"type": "string"},
                        "type": {"type": "string"},
                        "code": {"type": "string"},
                    },
                }
            },
        },
        "ClaudeErrorResponse": {
            "type": "object",
            "required": ["type", "error"],
            "properties": {
                "type": {"type": "string", "enum": ["error"]},
                "error": {
                    "type": "object",
                    "required": ["type", "message"],
                    "properties": {
                        "type": {"type": "string"},
                        "message": {"type": "string"},
                    },
                },
            },
        },
        "GeminiErrorResponse": {
            "type": "object",
            "required": ["error"],
            "properties": {
                "error": {
                    "type": "object",
                    "required": ["code", "message", "status"],
                    "properties": {
                        "code": {"type": "integer"},
                        "message": {"type": "string"},
                        "status": {"type": "string"},
                    },
                }
            },
        },
    }


def enrich_schema(schema: dict[str, Any]) -> dict[str, Any]:
    tags_seen = {item["name"] for item in TAGS}
    schema["tags"] = TAGS
    schema.setdefault("components", {})
    schema["components"].setdefault("schemas", {}).update(_components_schemas())
    schema["components"].setdefault("securitySchemes", {}).update({
        "ODAIKeyBearer": {
            "type": "http",
            "scheme": "bearer",
            "description": "Authorization: Bearer <ODAI API Key>（也兼容 OpenAI 客户端）。",
        },
        "ODAIKeyHeader": {
            "type": "apiKey",
            "in": "header",
            "name": "x-api-key",
            "description": "x-api-key 请求头（兼容 Anthropic / OpenAI 客户端；也接受 api-key 头）。",
        },
        "GeminiApiKey": {
            "type": "apiKey",
            "in": "query",
            "name": "key",
            "description": "Gemini 兼容 ?key= 查询参数。",
        },
    })

    paths = schema.setdefault("paths", {})
    for path, methods in paths.items():
        for method, op in list(methods.items()):
            if not isinstance(op, dict) or method.startswith("x-"):
                continue
            tag = _tag_for(path)
            if tag not in tags_seen:
                tag = "Overview"
            op["tags"] = [tag]
            summary = CORE_SUMMARIES.get((method.upper(), path))
            if summary:
                op["summary"] = summary
            elif not op.get("summary"):
                op["summary"] = op.get("operationId") or f"{method.upper()} {path}"
            if path.startswith("/api/"):
                _add_internal_error_responses(op, path, method.upper())
            if path == "/healthz":
                op.setdefault("responses", {})["503"] = {
                    "description": "数据库、schema 或调度器关键检查失败时返回（非统一错误封装）。",
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "status": {"type": "string"},
                                    "checks": {"type": "object"},
                                },
                            }
                        }
                    },
                }

    for spec in GATEWAY_SPECS:
        path_item = paths.setdefault(spec["path"], {})
        path_item[spec["method"]] = _gateway_operation(spec)

    return schema


def install(app: Any) -> None:
    """Replace app.openapi with the enriched schema generator (lazy, cached)."""

    def custom_openapi() -> dict[str, Any]:
        if getattr(app, "openapi_schema", None):
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=(
                "ODAI 面板与统一 AI 网关接口契约。运行时 /docs、/redoc 与 "
                "/openapi.json 默认关闭；本 schema 通过 app.openapi() 离线生成。"
            ),
            routes=app.routes,
            tags=TAGS,
        )
        enrich_schema(schema)
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi
