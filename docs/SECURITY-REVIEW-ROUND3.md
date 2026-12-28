# 安全复核第三轮（2026-12-28，本地 main 工作区）

范围：SSRF 全出口、SQL 注入面、路径穿越/符号链接、反序列化/代码执行/模板注入、密钥轮换流程（credential encryption key、session、backup encryption、内部 gateway vault）。本轮只修改本地 `~/workspace/odai-work/signin-panel` 的 `main` 工作区，未提交、未部署、未接触服务器、生产数据或生产密钥。按要求**跳过**：Key copy 明文移除、备份加密默认启用、viewer 账户池可见范围。

## 发现清单与修复（按严重度）

| 级别 | 发现 | 修复 |
| --- | --- | --- |
| 高 | `openai_web_image._web_client` 未挂共享 SSRF 策略；上游返回的 `download_url` 只校验 http/https 就被下载，可指向私网/元数据地址（代理场景下也可被利用）。 | 所有网页生图请求（包括 `download_url` 下载）统一挂 `relay_http.request_hooks(proxy)`；私有/保留/多播地址、重定向（本身关闭）、DNS 重绑定由共享 hook 在每次请求校验并钉扎 IP。 |
| 高 | `providers._http` 非 relay 分支仅在配置 `www.codebuddy.ai` 专用 mount 时安全，直连或无专用 mount 时没有 `request_hooks`，且 `follow_redirects=True`；`login._request` 非 relay 分支同样缺失 hook。可因公开站点重定向或 DNS 重绑定访问内网。 | 两者在无专用 CodeBuddy mount 时统一挂 `relay_http.request_hooks(proxy)`（专用 mount 只允许原 CodeBuddy 域名并做固定 TLS 校验，继续保留）；relay 分支保持原 hook。 |
| 高 | `pricing._fetch_litellm/_fetch_openrouter`、`oauth._exchange_*`、`openai_provider._sync_client/_async_client`、`openai_subscription._token_request`、`zcode_relay` 全部出站客户端没有共享 hook；其中价格同步还默认 `trust_env` 并使用 `follow_redirects=True`，OAuth/官方客户端也可能继承环境代理。 | 全部接入共享策略：价格同步/OAuth/Zcode 挂通用 `request_hooks` 并 `trust_env=False`、`follow_redirects=False`（价格同步保留重定向但每个重定向请求都过 hook）；OpenAI 官方客户端固定域名 allowlist（`api.openai.com`、`chatgpt.com` / `auth.openai.com`），无重定向、TLS 校验；HTTP(S) 代理 CONNECT 场景由 allowlist + 代理解析 + 原主机名 TLS 校验保证，直接连接仍做 DNS 公网校验与 IP 钉扎。 |
| 中 | Dot webhook 仅用 `ipaddress.is_global` 判断，Python 中 `224.0.0.0/4`、`ff00::/8` 多播地址 `is_global=True` 会被放行；IPv4-mapped IPv6 未归一化。 | `_webhook_post` 统一拒绝 `not is_global or is_multicast or is_reserved`，并把 `IPv6Address.ipv4_mapped` 归一化后检查；仍保持只解析一次、校验全部 A/AAAA、钉扎首个地址、HTTPS 443、不跟随重定向、限额与超时。 |
| 中 | 凭据加密密钥轮换缺少旧密钥解密与迁移：仅替换 `ODAI_CREDENTIAL_KEY` 会使账号/设置/兑换码/official OpenAI 密文及 Dot 密文不可读；兑换码 `code_hash` 绑定当前密钥，换钥后无法按哈希查找。 | `db.py` 支持 `ODAI_CREDENTIAL_KEY_PREVIOUS` / `ODAI_OPENAI_CREDENTIAL_KEY_PREVIOUS`（可逗号换行分隔多把旧密钥）解密旧密文；当前密钥始终用于新写入；`redeem_code_hashes()` 支持旧键查找与懒迁移；新增 `db.rotate_credential_secrets()` 事务化重加密 accounts（含 official key/OAuth 内层密文）、profile proxy、settings、redeem_codes/redeem_logs（同步更新 code_hash）、dot connectors/tasks/subscriptions，无法解密的行计入 `failed` 且不改写；`deploy/rotate_secrets.py credential` 提供 dry-run/apply。 |
| 中 | 内部 `.gateway-vault` 无旧密钥回退与轮换工具；轮换会使 `gateway_keys.sealed_key`、`test_traces`、Responses compaction 密文不可读。 | `gateway_db` 增加 `.gateway-vault.previous` 回退（读取 sealed_key、trace、compaction token 时尝试当前+旧文件），`deploy/rotate_secrets.py gateway-vault` 可在本地重加密 `gateway_keys.sealed_key`/`test_traces` 并原子切换密钥，旧密钥保留为 `.previous`。 |
| 中 | 备份脚本 `backup_db.py` 用 `exists()/is_file()` 跟随符号链接，数据目录中 `panel.db`/`community.sqlite` 若被替换为符号链接会读取链接目标。 | 改为 `lstat()` 要求源数据库必须是普通文件，拒绝符号链接/非普通文件；保持备份输出 `600`、目录 `700`。restore/rebuild 原有的 manifest 白名单、sha256/大小校验、`lstat` 普通文件拒绝、`O_NOFOLLOW`、目录重叠拒绝继续保留；补充恢复工作目录与数据目录双向重叠拒绝。 |
| 中 | 预演图片接口 `main.test_image_preview` 直接 `path.read_bytes()`，若预览目录中存在符号链接可越界读文件；预览写入临时文件使用 `write_bytes` 也会跟随符号链接。 | 读取前校验 `resolve()` 必须位于 `DATA_DIR/test-images` 内且目标不是符号链接/须为普通文件；临时文件写入改为 `O_NOFOLLOW` + `fsync` + `os.replace`。 |
| 低 | 未发现 SQL 注入、反序列化（pickle/yaml/tar/zip）、`eval/exec`、服务端模板注入或其他路径穿越问题。 | 见下方盘点与回归测试。 |

## SSRF 全出口盘点

共享策略实现于 `app/relay_http.py`：拒绝非 http/https、空 host、UserInfo；DNS（直连系统解析 / 代理场景经配置代理做 DoH）结果任一地址为私网、回环、链路本地、保留或多播即拒绝；将 URL host 改写为校验后的 IP、保留原 `Host` 头和 SNI/TLS 校验；重定向由客户端对每个新请求重新触发 hook。HTTP(S) 代理隧道 HTTPS CONNECT 场景不会把用户可控域名直接交给本地解析，通用/中转请求仍会经代理做 DoH 公网校验；固定官方域名使用 allowlist + 代理解析 + 原主机名 TLS 校验。

| 出口模块 | 目标来源 | 当前防护 | 本轮状态/测试 |
| --- | --- | --- | --- |
| `relay_http.public_address/request_hooks` | 中转站/解析域名 | 私网/保留/多播拒绝、代理 DoH 缓存、IP 钉扎、Host/SNI、重定向逐跳校验 | 已有测试 + 本轮补充多播/映射地址测试 |
| `chat._client` | 供应商固定域名/已校验凭据 endpoint；中转 `base_url` | 中转挂 hook；非中转 CodeBuddy 走固定域名专用 mount，其他挂 hook | 已有测试保留 |
| `extra_chat._client` | 固定平台域名 | 始终挂 hook，重定向逐跳校验，`trust_env=False` | 已有测试保留 |
| `providers._http` | 固定平台域名 + 已校验自定义 endpoint；relay `base_url` | relay hook；非 relay 无 CodeBuddy mount 时挂 hook，重定向逐跳校验；解析凭据阶段对自定义 endpoint 做公网校验 | **修复缺失 hook**；回归测试 `test_provider_and_login_non_relay_clients_attach_policy_hooks` 等 |
| `login._request` | 固定登录域名；中转登录 | relay hook；非 relay 无 CodeBuddy mount 时挂 hook；`trust_env=False` | **修复缺失 hook** |
| `gateway_router.get_async_client` / `gateway_api` / `reconciliation` | 中转站/官方账户 | 异步 hook（`asyncio.to_thread` 校验）、共享连接池按 `(proxy, netloc)` 隔离、无重定向 | 已有测试保留 |
| `pricing._fetch_litellm/_fetch_openrouter` | 固定 Litellm/OpenRouter URL | **新增通用 hook**、`trust_env=False`；保留重定向但每跳均校验并钉扎 | 新增 wiring 测试 |
| `oauth._exchange_github/google/gitee` | 固定 GitHub/Google/Gitee 域名 | **新增 hook**、`trust_env=False`、`follow_redirects=False` | 新增 wiring 测试 |
| `openai_provider` 同步/异步客户端 | 固定 `api.openai.com`/`chatgpt.com` | **新增固定域名 hook/allowlist**、无重定向、TLS、独立代理；直连校验并钉扎，HTTP 代理 CONNECT 不做多余 DoH | 新增 wiring/allowlist 测试；保留现有代理 CONNECT 回归 |
| `openai_subscription._token_request` | 固定 `auth.openai.com` | **新增固定域名 hook/allowlist**，无重定向/不继承环境代理 | 新增 wiring 测试 |
| `openai_web_image._web_client` | `chatgpt.com` + 上游返回的 `download_url` | **新增通用 hook**，`download_url` 私网/保留/重定向/DNS 重绑定均拦截 | 新增 wiring/私网拦截测试 |
| `zcode_relay` 全部客户端 | 固定 `api.z.ai`/`zcode.z.ai` | **新增 hook**，`trust_env=False` | 新增 wiring 测试 |
| `dot_bridge._webhook_post` | 用户订阅的 webhook URL | 仅 HTTPS 443、无 UserInfo/片段、拒重定向、全部解析地址公网、钉扎首个地址、响应大小/超时限制 | **修复多播/IPv4-mapped 校验**，新增测试 |
| `openai_browser` | 固定 ChatGPT/OpenAI OAuth 页面、CDP `127.0.0.1` | Chrome 仅导航固定授权流程 URL，本地 CDP 回环调试端口，不接收用户提供的任意 URL；代理为账户绑定代理 | 作为受控浏览器例外记录；不新增任意导航入口 |
| 头像 | 用户资料头像库 / OAuth 资料 | 服务端不抓取头像；资料头像必须命中白名单库（本地静态/data/https），社区只输出本地 `/static/avatars/...` 正则路径 | 已有第二轮测试 + 本轮补充社区过滤测试 |
| SMTP | 超管配置的 SMTP host/port | 仅拥有设置管理权限的管理员可配置/测试；运维常用本机 SMTP relay，未强制公网 IP 钉扎 | 记录为受信任运维配置例外；不随请求数据改变 |
| 代理节点配置 | 超管/账户配置的 proxy URL | 代理本身允许 `127.0.0.1:10809` 等本机代理；所有经代理的目标请求仍受上述 hook 约束（固定官方域名另加 allowlist/TLS） | 已有代理策略测试保留 |
| `auth` 邮件、部署脚本 | SMTP、`rebuild_drill`/`check_codebuddy` 等 | `rebuild_drill` 仅访问 `127.0.0.1` 随机端口；`check_codebuddy` 使用专用 CodeBuddy mount；未发现生产业务外的新任意出口 | 记录在盘点 |

## SQL 注入面盘点

检查了全部动态 SQL 拼接与用户过滤入口：

- `auth.update_profile` / `db.update_account` / `notices` / `notice_events` / `hosting` / `retention` 等动态字段名均来自代码内固定白名单或校验后的常量，值均使用 `?` 参数。
- `db._table_columns`、`history.migrate`、`hosting/ledger`、`hosting/quality`、`hosting/sla`、`hosting/forecast`、`billing_audit`、`db_maintenance` 的表名/列名来自内部常量或 `sqlite_master`/schema 元数据，不接受 API 原文；`savepoint` 名称经正则清洗。
- `platform_db.list_audit_logs`、`gateway_db.list_model_prices/list_usage_logs` 的搜索词均作为参数绑定；`filters` 字段名仅允许固定映射 `USAGE_FIELDS`；`LIKE` 通配符只影响搜索范围，不构成注入。
- `sharing.overview` 的排序只接受固定枚举（`created_asc/calls/tokens/revenue`），其他值回退默认；`q/log_q` 使用参数化 `instr/lower`；`sharing.batch` 的 `kind` 先经过固定枚举校验再拼接 `enabled_{kind}`；`IN (...)` 列表只拼接 `?` 占位符，列表元素全部绑定。`gateway_db._percentile_point/_top_error_values` 对列名有白名单断言。
- 回归：`tests/test_security_review_round3.py::SQLInjectionReviewTests` 用 `' OR 1=1 --`、`id; DROP TABLE users --` 探测审计搜索、模型价格搜索、用量过滤、主机概览排序、批量操作和动态列名，验证结果为空/400/422 且表未被破坏。

## 路径穿越与符号链接盘点

- 静态文件：`/static` 由 Starlette `StaticFiles` 挂载，目录穿越路径不返回文件；回归测试覆盖 URL 编码 `..`。
- 预览图片：`db.test_image_path` 强制整数化账号/运行 ID；本轮补充路径解析必须落在 `DATA_DIR/test-images` 内且拒绝符号链接；临时写入使用 `O_NOFOLLOW`。
- 头像：用户头像受 `avatar_library` 白名单约束，社区只返回匹配 `/static/avatars/<name>.<ext>` 的本地路径，不存在服务端文件读取。
- 备份/还原/重建：`backup_db` 拒绝数据源符号链接（本轮修复），备份/清单权限 `600`、目录 `700`；`restore_drill` manifest 仅允许 `panel.db/community.sqlite`、拒绝符号链接/非普通文件、`O_NOFOLLOW` 写工作目录、拒绝工作目录与数据目录/备份目录重叠（本轮补齐双向重叠）；`rebuild_drill` 拒绝符号链接目标、与数据/备份/源码重叠、非空目录除非 `--force`；`cleanup_backups/releases/venvs` 均拒绝删除符号链接并使用 `realpath`/父目录约束。
- 浏览器 profile 目录：按整数账号 ID 拼接在 `DATA_DIR/chatgpt-profiles` 下；模型/客户端图标只允许正则 ID 或 data:image 限额 PNG；代码/目录枚举只读固定应用目录。
- 未发现上传/下载/导出接口中的用户可控相对路径拼接；本轮未改动既有业务路径行为。

## 反序列化 / 动态执行 / 模板注入盘点

- 服务端仅使用标准库 `json` 解析 JSON；未发现 `pickle`、`yaml`、`marshal`、`shelve`、`dill`、`tarfile`、`zipfile` 解压路径。
- 未发现 `eval(`、`exec(`、`__import__`、`shell=True` 或服务端模板渲染（无 Jinja/模板引擎；前端为静态构建产物）。
- `openai_browser` 的子进程为固定 Chrome/Xvfb 启动命令与 Python 启动引导，不拼接用户输入；`gateway_db` 的 compaction/trace 解压为内部加密数据，先解密后解析 JSON。
- 回归：`tests/test_security_review_round3.py::DeserializationReviewTests` 静态扫描 `app/` 与 `deploy/` 禁止危险反序列化/执行模式，并覆盖非法凭据 JSON 报错；文档记录作为无问题处覆盖。

## 密钥轮换流程（本地演练与运维步骤）

所有演练仅使用临时目录与临时随机生成的 Fernet 密钥，未读取或修改生产环境/密钥。

### 1. credential encryption key（`ODAI_CREDENTIAL_KEY`，兼容 `ODAI_OPENAI_CREDENTIAL_KEY`）

- 读写规则：当前主密钥优先使用 `ODAI_CREDENTIAL_KEY`，为空时回退 `ODAI_OPENAI_CREDENTIAL_KEY`；旧密钥通过 `ODAI_CREDENTIAL_KEY_PREVIOUS` / `ODAI_OPENAI_CREDENTIAL_KEY_PREVIOUS` 注入（支持逗号或换行分隔多把）。解密按顺序尝试当前与旧密钥；所有新写入始终使用当前主密钥。
- 影响范围：账号凭据、账号 profile 的 `proxy_url_enc`、settings `schedule`、兑换码/兑换日志、官方 OpenAI 内层 `official_key_v1` / `official_oauth_v1`、Dot 连接器/任务/订阅密文。兑换码哈希使用当前密钥 HMAC，查找时同时尝试旧密钥哈希并在命中后懒迁移。
- 步骤（建议维护窗口或确保所有 worker 同步收到新+旧密钥环境变量）：
  1. 完整备份数据目录/`panel.db` 与当前密钥（密钥与数据库分开放置）。
  2. 设置 `ODAI_CREDENTIAL_KEY=<新密钥>`，`ODAI_CREDENTIAL_KEY_PREVIOUS=<旧密钥>`（若官方保险库使用独立旧键也设置对应 `_PREVIOUS`）；启动或滚动更新全部 worker（滚动期间新旧 worker 都能读旧数据；旧 worker 不识别新写入密文，建议先全部切换后再执行迁移）。
  3. 先 dry-run：`python deploy/rotate_secrets.py credential --data-dir <数据目录>`；确认 `failed=0` 与各计数，再执行 `--apply`。
  4. 验证账号、profile 代理、设置、兑换码、官方 OpenAI 和 Dot 数据；观察一个回滚窗口后移除旧密钥环境变量，再重新运行一次 dry-run 确认 `failed=0` 且改动计数为 0。
  5. 若需回滚到旧密钥：保留旧密钥并让旧密钥成为新的当前密钥、新密钥放入 `*_PREVIOUS`，再执行同一迁移脚本（不能直接删除旧密钥，否则旧密文永久不可读）。无法解密的行会明确计入 `failed` 并保持原样，不会覆盖破坏。
- 脚本 `deploy/rotate_secrets.py credential` 只输出计数，不输出密钥/行内容。回归测试覆盖旧键可读、全表重加密、移除旧键后新键独立可读、兑换码可查找兑换、重复迁移幂等、缺失旧键时失败计数且不损坏数据。

### 2. session

- 登录会话使用服务端随机 256-bit token，数据库只存 SHA-256(token)，不存在需要轮换的签名密钥。轮换语义为**全量撤销会话**，强制所有用户重新登录。
- 操作：`python deploy/rotate_secrets.py sessions --data-dir <数据目录> --apply`（先 dry-run 可查看 `would_revoke`）；也可由接口 `POST /api/auth/sessions/revoke-others`、改密自动撤销或管理员停用/改权限触发。脚本不输出 token；回归测试验证旧 token 失效且新登录可建立。会话 TTL 由 `ODAI_SESSION_TTL_SEC` 控制，缩短 TTL 不会立即使旧 cookie 失效，需配合全量撤销。

### 3. backup encryption（`ODAI_BACKUP_ENCRYPTION_KEY_FILE`）

- 现状：备份加密为可选 Fernet；旧备份必须用旧密钥解密，不能仅替换密钥文件后假定旧备份可读。`deploy/rotate_secrets.py backup` 可在不改动原备份的前提下，把指定加密备份目录重加密到新目录：
  ```bash
  python deploy/rotate_secrets.py backup \
    --source /path/to/old-backup --dest /path/to/rotated-backup \
    --old-key-file /path/to/old.key --new-key-file /path/to/new.key \
    --apply
  ```
  脚本校验原 manifest 哈希/大小，用旧密钥解密并以新密钥重新加密每个数据库、重算 manifest 的 size/sha256 与加密标记，原子写入新目录；dry-run 只校验旧密钥可解密；原备份保持不变，旧密钥仍可恢复原备份。密钥文件必须普通文件、拒绝符号链接，权限过宽仅告警不泄露密钥。
- 运维流程：先保存新密钥并切到新密钥文件（新备份立即用新钥）；保留旧密钥直到所有旧加密备份被重加密或超过保留期并完成一次 `restore_drill.py` 验证；确认全部可恢复后才销毁旧密钥。丢失备份密钥无恢复途径。`deploy/BACKUP.md` 已同步记录。
- 回归测试：`RotationScriptsTests.test_backup_reencryption_rotates_key_without_leaking_or_losing_data` 覆盖旧钥错误失败无残留、新目录用新钥恢复成功、旧备份仍用旧钥恢复、输出不含密钥。

### 4. 内部 `.gateway-vault`（Key copy / trace / compaction）

- `.gateway-vault` 是数据目录内独立随机 Fernet 密钥文件（不是环境变量密钥文件），用于 `gateway_keys.sealed_key`、`test_traces` 和 Responses compaction 派生密钥。
- 本轮增加 `.gateway-vault.previous` 读取回退，并提供命令：
  ```bash
  python deploy/rotate_secrets.py gateway-vault --data-dir <数据目录> --apply
  ```
  脚本校验/读取现有密钥、重加密 `gateway_keys.sealed_key` 与 `test_traces.payload` 到新密钥、原子替换 `.gateway-vault` 并把旧密钥保留为 `.gateway-vault.previous`（权限 `600`）；旧 compaction token 在 `.previous` 保留期间仍可解，删除 `.previous` 后旧 compaction token 会明确提示重新生成。建议在停写或维护窗口执行并先备份数据目录；回归测试覆盖 dry-run/apply、密文重加密、旧 compaction 兼容与权限。Key copy 明文移除仍按任务要求跳过。

### 本地演练记录

- 新增 `tests/test_security_review_round3.py`（17 个用例/12 子测试）覆盖上述全部内容，本地执行 `.venv/bin/python -m pytest -q tests/test_security_review_round3.py` 通过。
- 本地全量回归 `.venv/bin/python -m pytest -q tests`：**1142 passed, 783 subtests passed**（仅临时 SQLite/临时目录/本地随机端口，无生产数据/密钥/服务器访问）。
- 原有安全回归（SSRF、relay DNS、代理策略、备份加密/异地副本、RESTORE/REBUILD drill、credential encryption、OAuth、OpenAI 协议等）全部保持通过；未改变既有业务功能和默认开关。
