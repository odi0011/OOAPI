# OpenAI 官方 API：上线门禁与回退

**状态：候选接入，默认关闭。** 以下是功能范围和上线条件，不表示已经发布或已通过真实 OpenAI、生产 TLS、恢复演练或计费对账验证。

## 接入范围

- 应用类型 `openai`（「OpenAI 官方 API」）与 New API、Sub2API 和兼容中转类型分开。支持两种互不混用的凭据：**OpenAI Platform 项目 API Key**，以及 **ChatGPT / Codex 订阅 OAuth**（官方授权码 + PKCE 一键登录，或导入 refresh token、access token、Codex `auth.json` / Sub2API / CLIProxyAPI 凭据 JSON）。ODAI 网关 Key 仍只用于客户调用 ODAI，不是 OpenAI 凭据。保存或更换凭据不会自动做生成测试。没有签到、余额接口或订阅额度换算。
- 项目 API Key 仅向 `https://api.openai.com/v1` 发送模型目录和生成请求：`GET /models`、`POST /chat/completions`、`POST /responses`。启用 TLS 校验，不跟随重定向，不继承环境代理，具备账户管理权限的用户可选择已配置的代理节点，不接受自定义地址、请求头或任意代理地址。管理用途的组织 Key 与项目 API Key 账户不接受 ChatGPT 网页密码、Cookie 或订阅凭据；仅 ChatGPT 订阅账户可在官方保险库中保存用于自动重登的邮箱、密码和 TOTP 密钥，且绝不发送到项目 API 端点。
- ChatGPT 订阅 OAuth 仅使用固定客户端 `app_EMoamEEZ73f0CkXaXp7hrann` 与 OpenAI 授权端点 `https://auth.openai.com/oauth/authorize`、`/oauth/token`，模型目录与生成固定发往 `https://chatgpt.com/backend-api/codex/models` 和 `/responses`。启用 TLS 校验，不跟随重定向，不继承环境代理；具备账户管理权限的用户可为订阅账户选择已配置的代理节点，不接受自定义上游地址、请求头或任意代理地址。授权链接与回调由后端生成、校验 state/PKCE；回调链接由用户复制粘贴。令牌只经现有官方保险库加密保存，API、日志、审计与错误消息均不返回 access/refresh/id token；刷新失败要求重新授权。订阅账户可与项目 Key 账户并存，但不可在管理接口中互相替换凭据。
- 两种凭据都支持无状态文本和调用方定义的函数工具，支持 JSON 与 SSE。订阅上游始终按流式 Responses 调用并在网关侧重组为客户端请求的 JSON/SSE；ODAI 会重新组装下游事件，Responses 函数参数等到终态确认后才下发，不承诺逐帧或资源 ID 与官方一致。达到输出预算可返回明确的 `length` / `response.incomplete`；未完成工具参数不会作为可执行调用交付。不是完整 OpenAI API：不提供上游会话续接、存储、后台生成、托管工具、文件/图像、原生压缩、其他协议或多候选 Chat。请求显式 `store: false` 不等于 OpenAI 零数据保留承诺。订阅模式拒绝 sampling 等 Codex 后端不支持参数，避免静默丢弃语义。
- 官方路由以凭据对应项目或订阅实际可见且新鲜的目录为准；显式别名须命中真实模型。订阅目录不会列出媒体/自动分流项，只保留文本响应模型。仅列出可见模型不等于已验证该模型的端点、能力、权限或峰值。使用原生模型已确认的标准费率（含输入、输出和缓存读取）或批准的显式覆盖；不套用通用未知费率或订阅换算。单组灰度优先使用独立官方组，不默认把现有中转流量、模型别名或用户 Key 改绑。
- 订阅访问令牌按 Codex CLI 0.180.0 的官方生命周期维护：每次模型目录/生成调用前检查有效期，在 JWT 剩余 5 分钟内或服务端 `earliest_refresh_at` 到点后，使用 JSON `grant_type=refresh_token`（含 `refresh_reason`）刷新，并保存响应中的轮换 refresh token 与 `earliest_refresh_at`；多个 worker 通过 SQLite 短租约串行刷新，CAS 写回，保留稳定凭据版本，不使已验证目录或排空请求失效。仅保存 access token 的导入在到期后必须重新授权。`earliest_refresh_at` 之前除非上游明确返回 401 `token_expired`（每个请求最多一次 `unauthorized_recovery` 刷新重试）不主动刷新。
- 401 分类处理：上游 401 响应只解析白名单错误码（如 `token_expired`、`token_revoked`），不保存或暴露响应正文。`token_expired`/未知 401 只允许一次强制刷新后重试原请求；`token_revoked`、`refresh_token_invalidated*` 绝不再次调用 refresh token（避免复用检测扩大吊销），立即标记账户需重登录并转交持久浏览器维护。重试仍失败返回 401 `subscription_reauth_required`，不会循环。模型目录、网关同步/流式调用、网页面板和生图测试共用同一恢复策略。
- 持久浏览器自动重登（可选增强）：每个 OpenAI 订阅账户使用独立持久 Chrome profile（`$SIGNIN_PANEL_DATA_DIR/chatgpt-profiles/<账户ID>`，0700），经官方 OAuth PKCE 授权链路为 ODAI 生成独立 refresh-token family。账户可保存 ChatGPT 登录邮箱、密码与 TOTP 密钥到官方保险库（与 OAuth token 同库加密，API 不返回明文，普通用户按统一账户更新权限使用）；授权被撤销或刷新 token 失效且不在冷却期时，以单实例串行启动 Xvfb + 有头 Chrome，优先复用已登录 profile，会话失效再用邮箱密码与 TOTP 登录，然后自动重试原请求一次。自动重登失败会写入 `profile.official_reauth_required` / `official_reauth_reason` / `official_reauth_failed_at`（300 秒冷却，补充登录凭据或重新导入后清除）。缺少 Chrome/Xvfb 或 `websockets` 时该增强自动禁用并返回明确的重登录提示，不影响其他账户。
- 自动重登通过 CDP 直接驱动本地有头 Chrome，不依赖 Playwright；代理凭据从命令行参数中剥离，经 CDP 认证事件传递；不记录授权码、token、密码、TOTP 或 profile Cookie。`ODAI_CHROME_PATH`、`ODAI_XVFB_PATH`、`ODAI_CHATGPT_PROFILE_DIR` 可覆盖默认路径。profile 目录包含网页会话 Cookie，应按与数据库同级的敏感数据保护并纳入加密备份；不要把 profile、数据库或保险库密钥提交到仓库。

- 官方生成的输出上限未指定时为 **2,048 Token**，最高 **8,192 Token**；更低的有效请求不被抬高，现有模型窗口限制仍然生效。按照**相同的实际输出上限**（含不可见推理 Token）和对实际请求序列化字节数、消息/工具开销作出的保守输入估算，一次性预留余额和 Key/分组限额；预留失败不发送生成请求。该输入估算不是提供方精确分词或账单保证，不适用于多模态等未支持用法。官方网关不会按已在客户端显示多少字符来续付预留。

## Dot 模型（ChatGPT Dots 桥接）

- 仅 ChatGPT 订阅账户可由具备账户更新权限的用户打开/关闭 **Dot 模型**（`profile.dots_enabled`）。开启后，该账户的模型目录追加公共模型 ID `dot`；关闭后目录立即移除并撤销连接器。开关与连接器信息接口沿用可信 HTTPS 管理入口门控，需要 `ODAI_OPENAI_KEY_ENABLED=1` 与有效的官方保险库密钥。
- 开启时为账户生成独立 MCP 连接器令牌（URL：`<站点>/dot/mcp/<token>`，也可用 `Authorization: Bearer` 访问 `/dot/mcp`）。令牌、订阅签名密钥和队列消息/结果均使用官方保险库加密存储；令牌只在可信 HTTPS 的账户详情接口中按需返回，列表与日志不返回。停用或重置地址会立即失效旧令牌、停用订阅并取消排队/运行任务。
- 本地桥接实现 MCP 2.0 无状态 JSON-RPC（`server/discover`、`initialize`、`ping`、`tools/list`、`tools/call`、`events/list`、`events/subscribe`、`events/unsubscribe`）与 MCP Events 签名 webhook 投递。ChatGPT 侧在 Plugins → Add → Create custom MCP server 填入接入地址，选择无 OAuth 鉴权，然后让 Dot 订阅 `task.available`（queue=`dot`）并使用账户详情里提供的指令调用 `list_tasks` / `claim_task` / `heartbeat_task` / `complete_task` / `release_task`。回调验证和事件投递仅允许公网 HTTPS 443、不跟随重定向、不继承环境代理；部署需保证服务器可直连 ChatGPT 回调域名。
- 管理端生图测试：付费订阅使用 Codex Images 接口；Free 订阅通过 ChatGPT 网页 `picture_v2` 会话流程消耗网页 `image_gen` 额度生成 PNG。每次调用需要账户绑定可用代理；网页生图额度由 `conversation/init` 展示，不作为统一 API 网关的图生图/文生图接口开放。
- `dot` 模型仅支持纯文本 system/user/assistant 对话，拒绝工具、工具结果、图片和音频。流式请求在等待期间发送 keep-alive，Dot 完成后一次性返回文本增量，不是逐 token 输出。它不调用 OpenAI 官方接口，也不依赖账户的 OpenAI 项目/订阅令牌完成生成。
- Dot 不提供真实 token 用量。网关按请求消息与回复文本估算输入/输出 Token 后进行预留、结算与限额校验，日志中记录 `model=dot`、`native_model=dot`、`native_app=openai` 并归属于对应账户，`price_snapshot.usage_source` 标明估算。未配置 `dot` 的模型价格覆盖时使用网关 `fallback_input_per_m` / `fallback_output_per_m` 作为内置费率；超管可在模型定价中为 `dot` 配置手动覆盖。该估算不适合作为精确账单。
- 反向代理必须把 `/dot/mcp` 与 `/dot/mcp/*` 转发到 ODAI 应用，保持 HTTPS `scheme` 可信（见滚动发布的本机 nginx 转发头配置），并且不要在该路径记录访问日志、请求体、查询串或令牌；建议对 `/dot/` 关闭 access log 或在日志中脱敏。`ODAI_OPENAI_CREDENTIAL_KEY` 是令牌/订阅/队列密文的解密密钥；轮换时先把旧密钥放入 `ODAI_CREDENTIAL_KEY_PREVIOUS`/`ODAI_OPENAI_CREDENTIAL_KEY_PREVIOUS`，切到新密钥并滚动更新全部 worker 后运行 `deploy/rotate_secrets.py credential --data-dir <数据目录>`（先 dry-run 再 `--apply`），确认 `failed=0` 并验证旧数据可读后再移除旧密钥（详见 `docs/SECURITY-REVIEW-ROUND3.md`）；备份和恢复时数据库与保险库密钥需分开妥善保管。
- 自动化回归覆盖开关门控、令牌泄漏检查、MCP 工具/事件验证与签名、任务生命周期、计时取消、网关同步/流式/Claude 协议调度与计量。ChatGPT 真实 Dot 的 MCP 连接器和事件投递仍需用自有账号在线验收。

## 开启前必检

1. **可信 HTTPS 管理入口。** 生产证书有效、浏览器与服务两端均验证 HTTPS。阻止公网和不可信邻居直达明文应用端口；遵循受信代理边界，入口丢弃客户端传入的转发头，再由经验证的入口提供可信协议信息。禁止在应用内直接把任意 `X-Forwarded-Proto: https` 当作 HTTPS。现有 `deploy/rolling.py` 的 Uvicorn worker 设置了 `proxy_headers=False`，所以仅在外面终止 TLS 再用 HTTP 转发**不能**让 ASGI `scheme` 成为 `https`。当前发布配置没有证明可信接入已就绪，必须先验收实际拓扑；用模拟凭据确认直连 HTTP、伪造转发头下不能录入凭据，真实可信 HTTPS 且具备账户权限的用户才可录入。未通过就保持关闭。
2. **独立保险库与开关。** 只通过受控运维密钥存储为服务注入有效的 `ODAI_OPENAI_CREDENTIAL_KEY`（Fernet），与 OpenAI 项目 Key 不同；不要写进仓库、浏览器配置、镜像、聊天、日志或数据库。需要相同密钥的 worker 使用同一个受控版本。只有 `ODAI_OPENAI_KEY_ENABLED=1` 且保险库可用时才开启。缺失、非法或不匹配的保险库密钥应使官方接入不可用，不允许解密失败后找别的凭据转发。密钥只由具备账户权限的用户经受信入口录入或更换；前端表单不回显旧值。对入口、反代、应用、监控与追踪验证不记录授权头、管理请求体、模型请求内容或秘密。
3. **服务/数据恢复。** 确认生产实际 `SIGNIN_PANEL_DATA_DIR`，对活动 SQLite 使用在线备份或一致快照，不只复制 WAL 主文件。保留既有账号、分组、路由、账目和整个数据目录内的服务状态（含 `chatgpt-profiles` 持久登录 profile）；保险库密钥在另一个受控位置具备恢复能力，不与数据库备份同包。先在隔离环境演练恢复、检查灰度及上一发布版本能否读取同一份副本。更换项目 Key 与轮换保险库密钥是不同操作；未验证现存密文迁移和恢复前，不直接替换保险库密钥；轮换须保留旧密钥为 `*_PREVIOUS` 并用 `deploy/rotate_secrets.py credential` 完成迁移后再移除旧密钥（见 `docs/SECURITY-REVIEW-ROUND3.md`）。启用自动重登需在生产机安装 Chrome/Chromium 与 Xvfb，并确认运行 Python 环境有 `websockets`；安装前核对磁盘与内存余量，缺失时功能会安全降级为人工重新授权。
4. **滚动发布与真实接口门禁。** 用候选提交和对应构建产物在隔离 Linux 完成验证。对照 [滚动发布说明](README.md)：发布归档须有 `static/app/index.html`；有上一版资产时 `deploy/release.sh` 还检查发行包的 `requirements.txt` 与上一版兼容（脚本以 `cmp` 比较）。这次本地源码快照省略了 `requirements.txt`，原远端版本库跟踪该文件，功能补丁不修改它。已取得对照件 `qa-evidence/baseline-requirements.txt`（SHA-256：`92C4084FB8B0514DAF63CD33CC58952CF4ADB13F01D82D65186CEACBB2E7CA20`），它只用于核对，不应用于覆盖正式文件；在完整候选发行包中确保原依赖文件未变、构建资产已收录。一切通过后再单独确认生产发布、真实费用和验证凭据；先以一个限制权限/用量的自有项目及独立灰度组验证真实目录、两种协议、费用与尾帧，再决定扩量。不要用用户的生产余额或流量做演练。

## 停用和回退

- 首选隔离官方分组，禁用官方成员，使新请求不再选中；保留原有中转分组和账号，不删除历史和密文。验证新请求的候选路由和模型列表；已发出的请求可能仍在进行，应等待正常排空。若怀疑凭据泄露，按安全事件流程撤销/更换受影响的项目 Key，并审阅项目用量；不能只靠隐藏 UI。
- 保持官方开关为关闭。当前滚动 supervisor 派生 worker 时传递自己的环境：编辑 service 环境再仅做普通 HUP reload **不会**让旧 supervisor 采用新环境。预先演练经过批准的停用方式，核实所有服务进程已接收状态；紧急时先隔离路由和必要的上游访问，不把 reload 当作已生效的停用。
- 必须回退代码时，按发布流程滚动回到已确认兼容的上一提交，核对 active 和新 worker；等待旧 worker 正常排空，不常规重启或强制清请求。早期版本未必识别官方项：先在隔离数据库验证保留官方行回退的行为。普通代码回退不覆盖数据库、不迁移旧中转账号、不回滚真钱义务或账单；仅在确认数据损坏、验证备份并获批时按恢复流程处理。默认展示 New API、Sub2API 与「其他兼容中转」的变化是入口分组，不是账户迁移。详见 [中转应用清单](OPENAI-RELAY-INVENTORY.md)。

## 隔离复验

在一次性 Linux 候选检出中执行。激活与候选发行环境版本一致的隔离 Python 环境（含 `pytest`），准备 Node/npm 和前端锁文件。`baseline-requirements.txt` 记录的是最小版本约束，并非分辨率确定的环境锁；实际复验记录 Python、安装的依赖版本和 Node 版本。不要载入生产服务的环境文件；不给测试进程出站权限，只有依赖准备可使用批准的制品库。模版维护一条测试路径，而非生产发布指令：

```sh
export SIGNIN_PANEL_DATA_DIR="$(mktemp -d)"
unset ODAI_OPENAI_KEY_ENABLED ODAI_OPENAI_CREDENTIAL_KEY OPENAI_API_KEY
python -B -m pytest -q -p no:cacheprovider tests/test_openai_app_contract.py tests/test_openai_app_e2e.py tests/test_openai_app_protocol.py tests/test_openai_router_contract.py tests/test_openai_subscription.py
python -B -m pytest -q -p no:cacheprovider tests
python -B qa-evidence/openai_provider_limits.py
python -B deploy/check_rolling.py
node --test frontend/src/openaiAccount.test.mjs frontend/test/*.test.mjs frontend/tests/*.test.mjs tests/*.test.mjs
(cd frontend && npm ci && npm run build)
git diff --check
```

公开网关端到端用 ASGI、临时 SQLite、实际路由和结算，替换上游 HTTP transport；不会向 OpenAI 发真实请求。滚动脚本自检用回环端口和自己的临时目录，不证明生产 HTTPS／systemd 配置。记录提交及构建产物、命令结果、失败用例和各环境范围。

浏览器复验应打开**实际构建的前端**，仅拦截本地或 `.invalid` 的模拟请求，阻断所有真实出站。配套 Chromium CDP runner 是 QA 工件（不假设已经随仓库分发），准备支持全局 `WebSocket` 的 Node、兼容 Chromium 和该脚本后，在候选根目录运行：

```sh
QA_OUT="$(mktemp -d)"
CHROME_PATH="$CHROMIUM" node "$OPENAI_UI_SMOKE_RUNNER" "$PWD/static/app" "$QA_OUT"
```

其中 `CHROMIUM` 和 `OPENAI_UI_SMOKE_RUNNER` 是本地 Chromium 可执行文件与 QA 工件 `ui-smoke.mjs` 的路径。没有工件时记录为未自动复验；手动等效检查：HTTP/关闭开关/普通角色下无 Key 输入；可信 HTTPS 超管才可新建或显式更换 Key，不回显旧 Key；只改名或取消轮换均不发送新凭据；没有隐式付费生成；旧中转可编辑；375px 无横向溢出。保存脱敏截图和控制台结果。CDP 模拟 HTTPS 不是生产 TLS 证明。

## 故障定位与来源边界

- 优先用 ODAI 请求 ID、时间、路由候选、应用类型、**真实模型 ID** 与状态码关联。`provider_disabled` 看开关/保险库；`catalog_unavailable` 看项目凭据、目录刷新及窗口；`model_not_found` 检查目录实有模型与别名交集；`pricing_unavailable` 先核对费率来源再调度。上游 `upstream_auth` / `upstream_permission`、`upstream_throttled`、`upstream_quota` 和 `upstream_interrupted` 不混为一类；缺上游终态的 SSE 不当作成功。订阅 401 另看 `subscription_reauth_required` 与账户 `profile.official_reauth_required` / `official_reauth_reason`：`token_revoked` 不应反复 refresh，补充加密登录凭据并安装 Chrome/Xvfb 后会自动重登；持续失败先核对 `official_reauth_failed_at` 冷却、代理出口与 profile 登录状态。诊断只记必要结构、计量和错误类别，不存凭据或模型请求原文，不通过新增回退绕过平台权限或限额。
- 查账时区分预留的保守估算和官方实报（含明确报 0）；核对 `price_snapshot.route.steps[*].official_budget` 的请求值、有效值和预留金额，以及 `price_snapshot.usage_source` 和原生费率。输入或输出实报缺失时返回 `official_usage_unavailable`，实报超出预留预算时返回 `official_budget_mismatch`，不把估算当作成功结算，不自动重复请求。已发送内容的 SSE 会用失败事件结束。有部分实报就只保留已知部分；`official_usage_state=unknown` 下的数值 0 不代表没有上游费用。ODAI 日志与项目账单是不同证据，不根据兼容 URL、站点品牌或模型别名推断来源和项目权益。
- ChatGPT 订阅和 API 计费相互独立；合格订阅若有 API 赠额，也是进入 API 组织另行使用。当前订阅接入使用 Codex OAuth 客户端/回调与 ChatGPT Codex 后端协议，具备账户权限的用户可录入其有权使用的账户凭据并作为自管网关上游；对外仍须遵守 ODAI 分组与 Key 授权。使用前请自行核对 OpenAI 条款、共享网关限制与账户授权范围。参考：[API 与 ChatGPT 计费](https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform)、[项目与 Key 权限](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform)、[Codex 认证](https://developers.openai.com/codex/auth)、[Sign in with ChatGPT 条款](https://openai.com/policies/sign-in-with-chatgpt-terms/)。
- 协议字段以官方文档为准：[Models](https://developers.openai.com/api/reference/resources/models/methods/list/)、[Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create/)、[Responses](https://developers.openai.com/api/reference/resources/responses/methods/create)。这些文档描述的是官方 API 能力，不是本站承诺完整透传。
