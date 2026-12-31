# ODAI API 契约与错误兼容说明

本文档记录 ODAI 面板内部 API、统一 AI 网关四协议接口、错误响应契约、
OpenAPI 暴露现状与向后兼容策略。实现与契约测试见：

- `app/api_errors.py`：内部 API 错误封装（旧 `detail` 保持不变，新增稳定字段）
- `app/openapi_contract.py`：`app.openapi()` 的 tags/summary/错误响应/网关动态路径补全
- `tests/test_api_contract.py`：OpenAPI 可生成、核心路径齐全、错误结构与前端解析兼容测试

## 0. 盘点结论摘要

- **OpenAPI 暴露**：改造前 FastAPI 已设置 `docs_url=None, redoc_url=None, openapi_url=None`（HTTP 文档关闭，但 `app.openapi()` 仍可生成）；自动生成的 schema 有 108 条路径，所有操作缺显式 tags（125 个操作 summary 为函数名自动生成），响应仅默认 200/422 泛型结构，动态 `/v1` 四协议路径完全不在 schema 中，且 catch-all `/{full_path}` 产生重复 operationId 告警。
- **内部错误形状现状**：233 处 `HTTPException` 均走 FastAPI 默认 `{"detail": ...}`；`detail` 绝大多数为字符串，`_input_error` 返回 `{"message","field"}`，FastAPI 请求校验返回数组 `[{"loc","type","msg"}]`，账户表单校验额外做静态脱敏；此前没有稳定 `code`、`message`、`request_id`。另有少数专用协议响应不套默认形状：`/healthz` 健康报告、`/dot/mcp` 的 `{"error":{"code","message"}}`、网关四协议原生错误对象。
- **前端解析**：`frontend/src/api.js` 的 `errorMessage` 依次读取 `detail` 数组（拼接 `msg`）、`detail` 字符串、`detail.message` 后回退；`err.field` 来自 `detail.field`；`sessionExpired` 依赖 401 + `X-ODAI-Session: invalid`。
- **本轮处理**：保留全部旧字段，只增量加入 `code/message/request_id` 与 `X-ODAI-Request-Id` 头；为内部接口补稳定错误码；网关四协议错误形状保持不变并在 OpenAPI 中按协议声明示例；隐藏 catch-all 并在 schema 中补录动态 `/v1` 路径；运行时 `/docs`、`/redoc`、`/openapi.json` 维持关闭。

## 1. OpenAPI 暴露现状与安全默认

| 项目 | 现状 |
| --- | --- |
| `/docs`、`/redoc`、`/openapi.json` | **关闭**。`app = FastAPI(..., docs_url=None, redoc_url=None, openapi_url=None)`，未登录或已登录 HTTP 请求均返回 404（统一错误封装，不含 schema 内容）。 |
| `app.openapi()` | **可生成**。用于本地工具、契约测试与离线文档；包含所有内部路由及动态 `/v1` 网关路径。 |
| operationId | 全部存在且唯一。内部路由沿用 FastAPI 自动生成值；动态网关路径使用显式稳定 operationId（如 `gateway_openai_chat_completions`）。原 catch-all 路由已从 schema 隐藏，避免重复 operationId 告警与内部通配路径泄露。 |
| tags / summary | 所有接口均有标签；核心接口补充中文 summary/description。 |
| 响应模型 | 内部接口成功响应大量使用 `dict[str, Any]`，schema 中仅体现为通用 object/空 schema；本轮**不强行**补所有业务响应模型，优先补高价值的统一错误响应声明与示例。 |
| 错误响应声明 | 内部 `/api/*` 接口声明 `400/401/403（非公开接口）/404（带路径参数）/422/429`，引用 `InternalErrorResponse` 并提供示例；网关路径按协议声明 `400/401/402/403/404/413/422/429/502/503/504` 与对应协议示例。 |

安全默认：**生产运行时保持 `/docs`、`/redoc`、`/openapi.json` 关闭**，避免向未登录用户泄露内部路由、参数结构与管理员接口细节；前端与网关客户端不依赖这些 HTTP 文档端点，因此关闭不会破坏现有客户端。

本地离线生成 schema：

```bash
.venv/bin/python -c 'import json; from app.main import app; print(json.dumps(app.openapi(), ensure_ascii=False, indent=2))'
```

## 2. 核心接口清单

以下路径均在 `app.openapi()` 中（动态网关路径由 catch-all 分发，在 schema 中显式补录）。

### 认证与会话（Auth）

- `GET /api/auth/me` 当前登录态与公开认证配置
- `POST /api/auth/login` 账号密码登录；`POST /api/auth/logout`
- `POST /api/auth/register`、`POST /api/auth/send-code`
- `PATCH /api/auth/profile` 资料/密码修改
- `GET /api/auth/sessions`、`DELETE /api/auth/sessions/{session_id}`、`POST /api/auth/sessions/revoke-others`
- `POST /api/auth/audit-notice` 内容审计通知确认
- `GET /api/auth/oauth/{provider}/start`、`GET /api/auth/oauth/{provider}/callback`
- `POST /api/auth/login/send-code`、`POST /api/auth/login/email`

### 账户托管（Hosting）

- `GET /api/hosting` 托管概览/用户或超管视图
- `POST /api/hosting/action` 提交/审核/暂停/恢复/撤回/驳回/分组等
- `POST /api/hosting/batch` 批量操作
- `GET /api/hosting/{aid}/runs`、`POST /api/hosting/{aid}/quota`
- `GET /api/hosting/{aid}/quality` 质量分构成解释、`GET /api/hosting/{aid}/guidance` 降权恢复引导（仅本人或超管）
- `GET /api/hosting/earnings`（附带收益预测与预算建议）、`GET /api/hosting/earnings/admin`
- `GET /api/hosting/earnings/forecast`、`GET /api/hosting/earnings/advice`、`GET /api/hosting/earnings/insights`
- `GET /api/hosting/review-sla`（超管待审核队列 SLA 聚合，另有 `/queue-sla`、`/sla` 别名）
- `GET /api/hosting/policy`、`PUT /api/hosting/policy`
- `POST /api/hosting/ledger/{ledger_id}/refund` 收益冲正

### 个人 Key 与测试（Keys）

- `GET /api/my/keys`、`POST /api/my/keys`
- `POST /api/my/keys/{key_id}/copy`（仅返回本人可复制明文，响应 `Cache-Control: no-store, private`）
- `PATCH /api/my/keys/{key_id}`、`DELETE /api/my/keys/{key_id}`
- `GET /api/my/usage`、`GET /api/my/groups`、`GET /api/my/group-cards`
- `GET /api/keys/{key_id}/models`
- `POST /api/keys/{key_id}/test/chat`、`POST /api/keys/{key_id}/test/image`
- `PUT /api/my/keys/{key_id}/price-prefs`、`GET /api/groups/{group_id}/model-pricing`

### 总览与通知（Overview / Notices）

- `GET /api/overview`、`GET /api/me/summary`、`GET /api/status`
- `GET /api/logs/facets`、`GET /api/logs/today`、`GET /api/logs/milestone`、`GET /api/logs/my`
- `GET /api/notices`、`POST /api/notices`、`POST /api/notices/read-all`、`POST /api/notices/read/{notice_id}`、`DELETE /api/notices/{notice_id}`
- `GET /healthz`（未登录健康检查；失败时 503 仍使用健康检查专用结构，不使用内部错误封装）

### 兑换码与管理（Redeem / Admin）

- `POST /api/redeem`、`GET /api/redeem/my-logs`
- `GET /api/admin/redeem-codes`、`POST /api/admin/redeem-codes`
- `POST /api/admin/redeem-codes/batch-action`
- `PATCH /api/admin/redeem-codes/{code_id}`、`DELETE /api/admin/redeem-codes/{code_id}`
- `POST /api/admin/users/{user_id}/balance`
- `GET /api/users`、`POST /api/users/batch`、`PATCH /api/users/{user_id}`
- `GET /api/settings`、`PUT /api/settings`、`GET /api/settings/history`、`POST /api/settings/history/{history_id}/rollback`、`POST /api/settings/smtp/test`
- `GET /api/admin/logs`、`GET /api/admin/logs/{log_id}/trace`、`GET /api/admin/data-retention`
- `GET /api/groups`、`POST /api/groups`、`PATCH /api/groups/{group_id}`、`DELETE /api/groups/{group_id}`
- `GET /api/pricing`、`PUT /api/pricing/{model_id}`、`DELETE /api/pricing/{model_id}`、`POST /api/pricing/sync`、`GET /api/pricing/adapters`
- `GET /api/route-checks`、`POST /api/route-checks`
- `GET /api/gateway/logs`、`GET /api/gateway/health-summary`
- `GET/PUT /api/accounts/{account_id}/billing`、账户 CRUD 与审核接口（`/api/accounts...`）

### 网关动态接口（默认前缀 `/v1`，可在系统设置修改）

| 协议 | 方法与路径 | 说明 |
| --- | --- | --- |
| OpenAI Chat | `POST /v1/chat/completions` | 兼容 Chat Completions，支持 stream |
| OpenAI Responses | `POST /v1/responses`、`POST /v1/responses/compact` | Responses 与上下文压缩 |
| Anthropic Claude | `POST /v1/messages` | Messages 协议，支持 stream |
| Google Gemini | `POST /v1beta/models/{model}:generateContent`、`:streamGenerateContent` | 支持 `x-goog-api-key` 与 `?key=` |
| Plain | `POST /v1/chat` | ODAI 简化纯文本对话 |
| Models | `GET /v1/models` | 当前 Key 可用模型列表 |
| Images | `POST /v1/images/generations` | 非流式单张 PNG，返回 b64_json |

鉴权头：`Authorization: Bearer <Key>`、`x-api-key`、`x-goog-api-key`、`api-key`（Gemini 兼容 `?key=`）。

### 附件与输入类型

`GET /v1/models` 的 `input_modalities` 仅列出当前可访问模型目录与网关适配器共同确认的能力。未声明的能力不作保证。对话端点按实际请求中的附件类型筛选模型变体和中转 Key。同一请求含多种附件时，单条线路需要同时满足所有类型。压缩端点仅接受文本。

智能适配完整保留用户直接发送的附件，无法无损转发时会返回 `400 unsupported_media`。通过鉴权的此类失败可按 `X-Request-ID` 查调用日志，扣费为零。客户端在发起 HTTP 请求前自行拒绝或移除附件时，网关无法从日志还原该附件。

启用智能适配后，最新一轮工具输出中的附件会在同一批工具结果之后按序发送。已被后续助手消息消费的历史工具结果保留文字和调用关系，不重复附图。当前批次的工具截图最多附最近 4 张，超量时向模型说明省略数量。用户直接附上的图片不受此限制。工具文字和附件编号留在原工具结果中。仅当调度前已确认无兼容路线时，才把不可传递的工具附件标为工具读取失败，允许智能体继续处理其余结果。日志记录附件类型、数量和适配原因。授权、冷却和上游拒绝均不触发此处理。

客户端仅支持图片时，可在「KEY 管理 → 视频转图」本地提取带时间标记的画面，复制或下载 PNG 后交给支持图片输入的模型。图片不包含音频，也无法完整保留帧间变化。

## 3. 内部 API 错误响应契约

### 3.1 结构（只做加法）

所有通过 `HTTPException`、路由校验、跨站中间件产生的内部 API 错误统一为：

```json
{
  "detail": "无权执行此操作",
  "code": "forbidden",
  "message": "无权执行此操作",
  "request_id": "req_0123456789abcdef"
}
```

- **`detail` 原样保留**：继续是字符串（历史主体）、`{"message": "...", "field": "..."}`（表单输入错误）、或 FastAPI 校验数组 `[{"loc","type","msg"}]`。账户创建/编辑表单 422 仍做静态字段脱敏，不返回提交的密钥内容。
- **`code`**：稳定内部错误码，不随中文文案调整而变化。
- **`message`**：可直接展示的文本；优先取 `detail` 中的字符串/`message`/校验 `msg`，否则按状态码给默认文案。
- **`request_id`**：本次请求关联 ID，同时写入响应头 `X-ODAI-Request-Id`（所有响应均有该头；网关协议错误体不强制加入该字段，保持协议形状）。

### 3.2 内部 API 稳定错误码表

| HTTP | `code` | 典型场景 |
| --- | --- | --- |
| 400 | `invalid_request` | 参数/业务输入无效、不支持的批量操作等 |
| 401 | `unauthorized` | 未登录/会话无效（保留 `X-ODAI-Session: invalid` 与 `Cache-Control: no-store`） |
| 402 | `payment_required` | 需要支付/充值（内部预留状态） |
| 403 | `forbidden` | 权限不足、仅超管、跨站请求拒绝、安全入口限制 |
| 404 | `not_found` | 资源/会话/通知/Key/账户不存在 |
| 405 | `method_not_allowed` | 路由方法不允许 |
| 408 / 504 | `timeout` / `gateway_timeout` | 请求或上游超时（内部 504 映射为 `gateway_timeout`） |
| 409 | `conflict` | 状态已变化、重复申请、冷却期等 |
| 413 | `payload_too_large` | 请求体过大 |
| 415 | `unsupported_media_type` | 媒体类型不支持 |
| 422 | `validation_error` | FastAPI 字段校验失败与业务 422 校验失败（`detail` 形状不同但 `code` 一致） |
| 429 | `rate_limited` | 登录/注册/兑换/密码等频率限制；保留 `Retry-After` 头 |
| 500 | `internal_error` | 内部错误（预留） |
| 502 | `bad_gateway` | 上游/代理异常（含账户接口上游 401 被映射为 502 并保留 `X-ODAI-Upstream-Status: 401`） |
| 503 | `service_unavailable` | 代理节点不可用、上游未返回有效结果等 |
| 其他 | `http_<状态码>` | 未列出的状态码兜底，保证 `code` 始终存在且稳定 |

特殊说明：

- `/healthz` 是健康检查报告，失败时返回自身 `{status, checks}` 结构（不加 `detail/code/message`）。
- `/dot/mcp` 是 MCP/JSON-RPC 接入协议，错误使用 `{"error": {"code", "message"}}` 协议形状，不套用内部封装。
- 422 账户表单脱敏错误仍只包含 `detail` 数组中的静态 `{loc,type,msg}`，新增字段位于顶层，不包含任何提交的凭据。
- 相关实现：`app/main.py` 的 `StarletteHTTPException` 与 `RequestValidationError` 处理器、`app/api_errors.py`。

### 3.3 前端 `api.js` 兼容性

`frontend/src/api.js` 的 `errorMessage` 按以下顺序解析旧结构：

1. `body.detail` 为数组：拼接各项 `msg`（422 校验错误）；
2. `body.detail` 为字符串：直接展示（401/403/404/429 等）；
3. `body.detail.message`：取 `message`（表单输入错误）；
4. 否则回退 `请求失败（${status}）`。

同时 `request()` 继续从 `data?.detail?.field` 读取表单字段并设置 `err.field`，并依赖
`X-ODAI-Session: invalid` 判断会话过期。因此本轮新增的顶层 `code` / `message` / `request_id`
不会破坏旧前端或第三方 API 客户端；新客户端可优先使用 `code` 做分支、`message` 做提示、`request_id` 做排障关联。

## 4. 网关四协议错误契约

网关错误由 `app/gateway_errors.py` 的 `public_error` 归一化（隐藏上游内部细节），再由
`app/gateway_protocols.py` 的 `format_protocol_error` 输出为各协议原生形状：

| 协议 | 形状示例（401） |
| --- | --- |
| OpenAI / OpenAI Responses / Plain / Images | `{"error": {"message": "...", "type": "invalid_api_key", "code": "invalid_api_key"}}` |
| Anthropic Claude | `{"type": "error", "error": {"type": "invalid_api_key", "message": "..."}}` |
| Google Gemini | `{"error": {"code": 401, "message": "...", "status": "INVALID_API_KEY"}}` |

**不把网关错误强行统一为内部 `detail/code/message` 形状**，以保持 OpenAI SDK、Anthropic SDK、
Gemini SDK 与现有网关客户端兼容。协议错误体之外仍带 `X-ODAI-Request-Id` 响应头。

网关公开错误码（跨四协议稳定；`error.type`/`status` 字段按协议大小写映射）：

| HTTP | 公开 `code` | 说明 |
| --- | --- | --- |
| 400 | `invalid_request_error` | 请求参数/端点/模型参数不匹配（特定错误保留 `context_length_exceeded`、`policy_denied`、`unsupported_request`） |
| 401 | `invalid_api_key` | Key 缺失或无效 |
| 402 | `insufficient_quota` | 余额/额度不足 |
| 403 | `permission_denied` | Key 停用/过期、IP/模型/分组/用户权限拒绝 |
| 404 | `not_found` | 模型、Key 或路径不存在 |
| 413 | `request_too_large` | 请求体过大 |
| 422 | `invalid_response` | 上游响应不完整/被截断 |
| 429 | `rate_limit_exceeded` | 限流或用量限制；保留 `Retry-After` |
| 502 | `bad_gateway` | 上游异常（特定保留 `dot_failed`、`upstream_empty`） |
| 503 | `service_unavailable` | 分组无可用账户、上游不可用、代理不可用等 |
| 504 | `timeout` | 请求/上游超时 |

流式场景沿用同一协议惯例：OpenAI Responses 使用 `response.failed` 事件，Claude 使用
`event: error` + `{type:error,error:{type,message}}`，OpenAI/Gemini 使用 SSE `data:` 错误对象。

## 5. 向后兼容与变更策略

1. **旧字段只增不改**：内部 API 的 `detail` 类型与语义保持；不删除或改名已有成功响应字段。
2. **新增字段可忽略**：`code` / `message` / `request_id` 及 `X-ODAI-Request-Id` 头是纯加法；旧客户端忽略即可。
3. **错误码稳定**：`code` 表按状态码稳定映射；新增业务语义需补充文档与测试，不改变已有状态码对应关系。
4. **协议边界不混用**：内部管理 API 用统一内部封装；网关四协议保持各自原生错误信封；`/healthz` 与 `/dot/mcp` 保留专用结构。
5. **文档安全默认**：HTTP `/docs`、`/redoc`、`/openapi.json` 默认关闭；不要为“方便”在生产直接暴露给未登录用户。
6. **契约守卫**：`tests/test_api_contract.py` 覆盖 OpenAPI 可生成、核心路径齐全、401/403/404/422/429 内部错误形状与 code、网关四协议 400/401/402/503 形状与 code、旧 `detail` 兼容及前端 `api.js` 解析字段存在。
