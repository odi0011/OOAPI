# 网关滚动发布

仅适用于 Linux、单机共享数据目录、兼容当前 Uvicorn 的版本。父进程保留端口，候选进程先在回环地址执行应用启动和首页检查。通过后启动公网监听，再通知旧进程停止接收并排空请求。交接瞬间两个版本可能同时接收。健康检查失败保留原进程，不回滚数据库。

## 首次启用

1. 在构建机运行前端构建并提交 static/app 与对应源码。检查目标提交、数据备份、内存及依赖。发布脚本只导出已提交的文件，不构建前端。
2. 在 /opt/signin-panel 执行 bash deploy/release.sh init <提交号>。只初始化一次。核对现有服务的用户、环境变量、数据目录和虚拟环境。
3. 在维护窗口把 signin-panel.conf 安装为 /etc/systemd/system/signin-panel.service.d/rolling.conf，执行 systemctl daemon-reload。现有单进程无法交出监听端口，待流量排空后首次重启 signin-panel.service，再核对首页、接口、日志和定时任务。

## 后续发布

运行 bash deploy/release.sh publish <提交号>。回滚使用相同命令指定旧提交。不要使用 restart。检查 /opt/signin-panel-releases/active 和 journalctl -u signin-panel。上次排空未结束时发布会被拒绝，确认后再试。保留活动、排空及回滚版本，按磁盘余量清理其他目录。旧版资源会复制到新目录以支持已打开的页面。

虚拟环境共享，禁止在线覆盖依赖。依赖、父进程逻辑、服务配置变更需要单独维护。数据库迁移必须前后兼容。进程内会话、限流、实时推送不共享，WebSocket 需要重连。旧 worker 排空默认强制超时 120 秒（`ODAI_DRAIN_TIMEOUT_SEC` 可调），超时会被 kill 并写入日志，`.draining` 标记随之清理，避免后续发布被永久阻塞；发布脚本等待 active 切换默认 180 秒（`ODAI_PUBLISH_WAIT_SEC` 可调）。定时任务及对账通过共享目录文件锁交接。

## 依赖锁定与虚拟环境升级

`/opt/signin-panel/.venv` 由 active、candidate 及排空中的旧版本共享，应始终是稳定符号链接（例如指向 `/opt/signin-panel/.venv-20261228c` 这类版本化目录）。在线执行 `pip install -U` 或覆盖包会立即影响仍在运行的旧进程，并让旧版本回滚时缺少匹配依赖。`requirements.lock` 锁定生产环境全量依赖（含传递依赖）的精确版本，`deploy/check_lock.py` 用当前解释器的 `importlib.metadata` 与 lock 比对，缺失或版本不一致都会失败，额外的开发包不影响结果；传入 `--requirements requirements.txt` 时还会校验其中每个直接依赖的 `>=` 下限被 lock 中锁定版本满足（lock 缺包或版本低于下限会失败并退出 1，解析不了的行报错退出 2）。

`release.sh publish` 在切换前使用 `deploy/check_venv.py` 明确记录并校验三项内容：venv 稳定路径的符号链接目标（原始目标与解析后路径）、venv Python 版本、目标 release 的 `requirements.lock`/`requirements.txt` 与实际 venv 的比对结果（内部仍调用目标 release 的 `deploy/check_lock.py --lock "$dest/requirements.lock" --requirements "$dest/requirements.txt"`）。以下情况 fail-closed 中止发布且不会 reload：venv 路径存在但不是符号链接、符号链接指向不存在/非目录目标、venv 解释器不可用、lock 缺失/解析失败/与实际 venv 不匹配、requirements 下限不满足。发布脚本不使用 `ODAI_VENV_*` 覆盖且 `/opt/signin-panel` 父目录不存在（本地无 venv 场景）时只打印明确告警并跳过校验，不影响现有本地测试；`stage` 与 `init` 不执行 venv 校验。可选 `ODAI_VENV_DIR`（默认 `/opt/signin-panel/.venv`）与 `ODAI_VENV_PYTHON`（默认 `$ODAI_VENV_DIR/bin/python`）用于本地/测试覆盖，显式解释器覆盖指向普通目录时打印警告并继续校验 lock。`deploy/check_release.py` 发布门禁在 `release.sh` 预检后通过 `ODAI_RELEASE_VENV_CHECKED=1` 避免重复校验；手动运行门禁时同样执行 venv 校验，本地无 venv 时明确跳过，已有 venv 损坏或不匹配则门禁失败。`release.sh stage` 在活动版本存在且新版 `requirements.txt` 与活动版不一致时只打印明确警告并继续（不再硬失败），依赖升级由 publish 阶段的 venv/lock 校验和发布门禁全量测试兜底。

`/healthz` 新增 `checks.venv`，只暴露 `ok`、`package_count`、`mismatch_count`、`python_version` 四个聚合字段，不包含路径、包名或版本明细。lock 按文件 `mtime_ns`/大小缓存解析结果，比对结果有短 TTL 缓存，避免每次健康检查重复读盘与扫描包；lock 缺失、不可读或格式错误时返回 `ok: null` 等未知值，不降级误报。lock 可读但实际包缺失或版本不一致时 `ok: false`、`status: degraded`（HTTP 仍为 200，不影响 critical 503 判断）。

标准切换/升级流程：

1. 修改 `requirements.txt` 中直接依赖的下限与 `requirements.lock` 中对应精确版本并先提交待发布代码，不直接改动共享 venv。
2. 在服务器新建独立版本化 venv 目录（例如 `/opt/signin-panel/.venv-YYYYMMDD` 或 `.venv-YYYYMMDDb`），使用离线 wheelhouse 按目标版本安装并验证启动、首页和关键接口；记录该 venv 中全部运行时依赖的实际版本（可用其 `pip freeze` 后去掉 pytest 等开发/测试工具及 pip/setuptools/wheel），写入 `requirements.lock`。
3. 用新 venv 执行 `.venv-YYYYMMDD/bin/python deploy/check_lock.py --lock requirements.lock --requirements requirements.txt`，确认退出码为 0 后提交新的 `requirements.lock`。
4. 在维护窗口通过原子符号链接切换稳定路径（保留旧 venv 供回滚）：
   ```sh
   sudo ln -sfnT /opt/signin-panel/.venv-YYYYMMDD /opt/signin-panel/.venv
   sudo systemctl restart signin-panel.service   # 让滚动父进程也改用新解释器
   bash deploy/release.sh publish <提交号>
   ```
   publish 会打印并校验新符号链接目标、Python 版本和 lock 比对结果，随后运行发布门禁，最后核对 `/healthz`（`checks.venv.ok`）、首页、接口和日志。

回滚流程：

1. 旧 release 的 `requirements.lock` 与当前 venv 不匹配时，`release.sh publish <旧提交号>` 会在 reload 前明确报 `Rollback blocked` 并给出切换 venv + 重启指引，不会静默失败。
2. 把 `/opt/signin-panel/.venv` 切回与旧 release lock 匹配的旧版本化 venv 目录，在维护窗口重启服务，再执行 publish：
   ```sh
   sudo ln -sfnT /opt/signin-panel/.venv-OLD-YYYYMMDD /opt/signin-panel/.venv
   sudo systemctl restart signin-panel.service
   bash deploy/release.sh publish <旧提交号>
   ```
3. 若旧 venv 已删除，先按旧 release 的 `requirements.lock` 从离线 wheelhouse 重建版本化 venv 并验证 `deploy/check_lock.py`，再执行上面的切链接 + 重启 + 回滚发布；禁止在线覆盖或原地降级仍被活动/排空进程引用的共享 venv。

旧 venv 常态化清理（`deploy/cleanup_venvs.py`）：

```sh
python3 deploy/cleanup_venvs.py                 # 默认 dry-run，只列出 kept/would-remove
python3 deploy/cleanup_venvs.py --keep 2        # 可配置保留的旧 venv 数（默认 2，最少 1）
python3 deploy/cleanup_venvs.py --apply         # 确认列表后显式删除
```

清理脚本始终保护当前 `.venv` 符号链接指向的 venv、除当前外最新的 `--keep` 个旧 venv（默认至少保护最近一个旧 venv）以及被运行中进程（`/proc/*/exe`、`cmdline`、`environ`、`cwd`）引用的 venv。默认 dry-run 不删除任何内容；`--apply` 还要求 `.venv` 是有效符号链接，并逐项执行安全护栏：只处理预期 `--base`（默认 `/opt/signin-panel`）直接子目录、名字匹配 `.venv-*` 的真实目录，拒绝符号链接本身、普通文件、目录外路径及当前目标。确认新版本稳定、没有旧 release/排空进程引用且离线 wheelhouse 可重建后再执行 `--apply`。

### 依赖安全审计与安全升级方案（2026-12-27）

本次以 `requirements.lock` 的 23 个锁定包为基准：用 `pip-audit 2.10.1 -r requirements.lock` 查询 PyPI advisory 数据，未发现已知漏洞（当前网络环境无法访问 OSV API，不能声称已覆盖 OSV 数据源）；用 PyPI JSON 查询各包最新版。结果为 17 个包已是最新，5 个包存在仅涉及 patch/minor 的安全升级候选，1 个包存在 major 升级应暂缓：

- 可升级项（已升级）：`fastapi 0.168.1 -> 0.169.0`（minor）、`starlette 1.10.0 -> 1.11.2`（minor）、`uvicorn 0.57.0 -> 0.58.0`（minor）、`qrcode 8.2 -> 8.3.1`（minor）、`opentelemetry-api 1.46.1 -> 1.46.2`（patch）。已用隔离临时 venv 按这 23 个包的目标组合（上述 5 项升级、其余保持锁定）验证，`deploy/check_lock.py` 通过且后端全量测试 922 passed；升级后 `starlette.testclient` 对 httpx 0.29 有弃用告警，后续需跟踪迁移到 httpx2。本地开发 `.venv` 已装有其中部分较新版本且缺少 `websockets`，与生产 lock 不一致属于本地漂移；不可为迁就本地 `.venv` 直接改 `requirements.lock`。
- 暂缓升级：`websockets 16.1.1 -> 17.4` 为 major，且浏览器自动重登可选路径使用 `websockets.sync.client.connect`，必须另行做 Chrome/Xvfb 环境回归，本次保持锁定 16.1.1。
- `requirements.lock` 当前无哈希。现有 `deploy/check_lock.py` 只接受 `name==version` 行，加入 `--hash` 会直接破坏门禁解析；本次保留格式不变。如需哈希加固，应单独立项扩展解析器与测试，并同步更新生成流程与发布文档。

### 本轮落地记录（2026-12-28）

生产 venv 本身没有 pip/ensurepip，但 apt 可安装 `python3-venv`（提供 ensurepip）。本轮采用以下方案，不覆盖共享 venv：

1. 在服务器通过 apt 安装 `python3-venv`，并在受控环境准备含目标版本组合的离线 wheelhouse；wheelhouse 包含上述 5 个升级包的目标版本、其余锁定包原版本以及保持 16.1.1 的 `websockets`。
2. 基于离线 wheelhouse 在服务器创建全新版本化 venv 目录（如 `/opt/signin-panel/.venv-YYYYMMDD`），按目标版本安装后验证 `import app.main`、启动、首页、关键接口，并用 `.gate-packages` 的 pytest 跑全量测试（922 passed）。
3. 用新 venv 的 `pip freeze` 生成并核对 `requirements.lock`（仅保留 23 个运行时包，排除 pip/setuptools/wheel 及 pytest 等开发工具），同步把 `requirements.txt` 下限上调为 `fastapi>=0.169`、`uvicorn>=0.58`、`qrcode>=8.3`（`httpx` 与 `cryptography` 不变），并用新 venv 执行 `deploy/check_lock.py --lock requirements.lock --requirements requirements.txt` 验证退出码为 0。
4. 通过 `/opt/signin-panel/.venv` 符号链接切换到新 venv 目录（或设置 `ODAI_VENV_PYTHON`），在维护窗口内重启 `signin-panel.service` 让滚动父进程改用新解释器，再执行 `bash deploy/release.sh publish <提交号>`；发布脚本的 publish 阶段会校验锁版本与下限，并运行全量门禁测试。
5. 旧 venv 目录保留用于回滚：把 `/opt/signin-panel/.venv` 符号链接切回旧 venv 目录（或改回 `ODAI_VENV_PYTHON`），在维护窗口重启服务，并用 `release.sh publish <旧提交号>` 切回旧 release；确认没有活动/排空进程引用后再清理旧目录。

`release.sh stage` 对活动版本与新版 `requirements.txt` 的差异已改为打印警告并继续，不再阻断依赖升级发布；实际依赖门禁由 publish 阶段 `check_lock.py --lock ... --requirements ...` 对目标 venv 与目标 lock/下限做校验，并由 `check_release.py` 的全量测试和前端/导入门禁兜底，其他门禁均未削弱。

### httpx2 / TestClient 弃用告警治理（2026-12-28）

- 方案决策：采用共存的最小安全方案，不做生产代码 `httpx -> httpx2` 全量迁移。`app/` 有 15 个文件、125 处 `httpx` 引用，覆盖同步/异步客户端、`codebuddy_proxy` 自定义 `HTTPTransport`/`BaseTransport` 连接池、流式响应、socks5/socks5h 代理及异常分类；全量迁移需要单独完成 API 差异与全量回归验证，风险较大。本次生产代码保持 `httpx[socks]==0.29.0`、`httpcore==1.0.9`、`socksio==1.0.0` 不变，仅新增 `httpx2==2.18.2`（`requirements.txt` 下限 `httpx2>=2.18.2`）、`httpcore2==2.18.2`、`truststore==0.10.5` 供 `starlette.testclient` 使用，lock 由 23 个包增至 26 个包；既有 `anyio==4.16.0`、`h11==0.16.0`、`idna==3.22`、`typing_extensions==4.16.0`、`socksio==1.0.0` 已满足新依赖与 socks extra，无需升级。
- 测试更新：`tests/test_dependency_lock.py` 更新 lock 精确版本表与直接依赖集合，新增断言确认 `httpx2`/`httpcore2`/`truststore` 已进入 lock 且生产 `httpx` 保留；新增 `test_testclient_uses_httpx2_without_deprecation_warning`，在当前解释器安装 `httpx2` 时用子进程将 `StarletteDeprecationWarning`/`DeprecationWarning` 转为错误，验证导入 `TestClient` 及应用请求无告警且实际使用 `httpx2`；本地 `.venv` 未安装 `httpx2` 时该测试 skip，不产生新增失败。
- 本地隔离验证（临时 venv 位于 `/tmp/opencode`，未提交临时文件，未改服务器、生产数据或密钥）：
  - 最小 venv `venv-httpx2-minimal`：安装 `starlette==1.11.2`、`httpx2[socks]==2.18.2` 及其依赖（`httpcore2 2.18.2`、`truststore 0.10.5`、`anyio 4.16.0`、`idna 3.22`、`h11 0.16.0`、`typing_extensions 4.16.0`、`socksio 1.0.0`）。验证 `starlette.testclient.httpx is httpx2`，同步 GET 请求与 WebSocket echo 均通过，`warnings.catch_warnings` 无告警，且在 `-W error::DeprecationWarning` 与 `-W error::UserWarning` 下均通过（`StarletteDeprecationWarning` 继承 `UserWarning`，需显式捕获/过滤 `UserWarning` 类别）。
  - 完整 venv `venv-lock-httpx2`：按更新后的 `requirements.lock` 离线安装全部 26 个运行时包并另装 pytest 9.2.0。`deploy/check_lock.py --lock requirements.lock --requirements requirements.txt` 输出 `dependency lock ok: 26 packages match`、`dependency requirements ok: 6 lower bounds satisfied`，退出码 0；`pytest tests/test_dependency_lock.py tests/test_healthz.py -q -W error::starlette.exceptions.StarletteDeprecationWarning -W error::DeprecationWarning` 为 `53 passed, 14 subtests passed`；含 `TestClient` WebSocket 用法的 `tests/test_model_adapters.py` 为 `11 passed`；`tests/test_dependency_lock.py` 与 4 个 `TestClient` 测试文件（`test_healthz`、`test_security_headers`、`test_api_contract`、`test_openai_subscription`）合计 `124 passed, 86 subtests passed`。
  - 对照本地 `.venv`（无 `httpx2`）：同两个测试文件为 `52 passed, 1 skipped, 14 subtests passed`，跳过的即上述 httpx2 用例，另有 1 条原有 Starlette 弃用告警；本地 `.venv` 对更新后的 lock 执行 `check_lock.py` 因缺少 `httpx2`/`httpcore2`/`truststore` 以及既有 `fastapi`/`websockets` 漂移而失败（退出码 1），属预期，需以隔离/目标 venv 校验为准。

服务器部署前离线 wheel 准备与安装步骤（不直接在线覆盖共享 venv）：

1. 在联网构建机下载新增三个包的 wheel 并记录校验和（三者均为纯 Python wheel，目标 Python 3.11+ 可用）：
   ```sh
   mkdir -p wheelhouse-add-httpx2-20261228
   python3 -m pip download --only-binary=:all: --dest wheelhouse-add-httpx2-20261228 \
     httpx2==2.18.2 httpcore2==2.18.2 truststore==0.10.5
   sha256sum wheelhouse-add-httpx2-20261228/*.whl > wheelhouse-add-httpx2-20261228/SHA256SUMS
   ```
   同时核对服务器现有离线 wheelhouse 保留 lock 中其余 23 个包的对应 wheel（特别是 `anyio 4.16.0`、`h11 0.16.0`、`idna 3.22`、`typing_extensions 4.16.0`、`socksio 1.0.0`，以及 `httpx 0.29.0`、`httpcore 1.0.9`）。将新 wheel 目录传到服务器并核对 `SHA256SUMS`；旧 wheelhouse 保持完整不覆盖，供回滚使用。
2. 在服务器用 `python3 -m venv` 创建独立版本化 venv（例如 `/opt/signin-panel/.venv-YYYYMMDD`），仅从离线 wheel 安装完整 lock（同时指定旧 wheelhouse 与新增目录）：
   ```sh
   OLD_WHEELHOUSE=/path/to/existing-wheelhouse
   NEW_WHEELHOUSE=/path/to/wheelhouse-add-httpx2-20261228
   NEW_VENV=/opt/signin-panel/.venv-YYYYMMDD
   python3 -m venv "$NEW_VENV"
   "$NEW_VENV/bin/python" -m pip install --no-index \
     --find-links "$OLD_WHEELHOUSE" --find-links "$NEW_WHEELHOUSE" \
     --only-binary=:all: -r requirements.lock
   ```
3. 在新 venv 验证新包、lock/下限一致性、TestClient 无告警与关键测试后再切换：
   ```sh
   "$NEW_VENV/bin/python" -m pip show httpx2 httpcore2 truststore
   "$NEW_VENV/bin/python" deploy/check_lock.py --lock requirements.lock --requirements requirements.txt
   "$NEW_VENV/bin/python" -W error::DeprecationWarning -W error::UserWarning \
     -c "import starlette.testclient as tc; assert tc.httpx.__name__ == 'httpx2'"
   PYTHONPATH=/opt/signin-panel/.gate-packages "$NEW_VENV/bin/python" \
     -m pytest tests/test_dependency_lock.py tests/test_healthz.py -q
   ```
   `check_lock.py` 应输出 26 个包匹配、6 个直接依赖下限满足并以 0 退出；`pytest` 应无 `StarletteDeprecationWarning` 且 httpx2 用例不被 skip。随后按上文标准流程把 `/opt/signin-panel/.venv` 符号链接（或 `ODAI_VENV_PYTHON`）指向新 venv，在维护窗口重启服务，再执行 `bash deploy/release.sh publish <提交号>` 并核对首页、接口、日志。
4. 回滚：
   - 首选：保留旧版本化 venv 与旧 wheelhouse，把 `/opt/signin-panel/.venv` 符号链接（或 `ODAI_VENV_PYTHON`）切回旧 venv，在维护窗口重启服务并 `bash deploy/release.sh publish <旧提交号>`；旧 release 的 23 包 lock 与旧 venv 匹配，无需卸载任何包。不要删除仍可能被活动或排空进程引用的旧 venv。
   - 若不得已已向某个现有 venv 原地装入新包（不推荐，仅可在确认无活动/排空进程引用或维护窗口停止进程后执行）：先切回旧 release/旧 lock，再仅卸载本次新增的三个包 `"$VENV/bin/python" -m pip uninstall -y httpx2 httpcore2 truststore`（不要卸载共享的 `httpx`、`httpcore`、`socksio`、`anyio`、`idna`、`h11`、`typing_extensions`），并可用旧 wheelhouse 按旧 `requirements.lock` 重建/校验：`"$VENV/bin/python" -m pip install --no-index --find-links "$OLD_WHEELHOUSE" --only-binary=:all: -r <旧 requirements.lock>`，再运行旧版 `deploy/check_lock.py --lock <旧 requirements.lock> --requirements <旧 requirements.txt>` 确认退出码 0。卸载 `httpx2` 后 Starlette TestClient 会回退到 `httpx` 并恢复弃用告警，但生产代码不依赖 `httpx2`，业务运行不受影响；新 lock 与旧 venv 不匹配时 `release.sh publish` 会按预期拒绝，须同步回退代码与 lock。

### websockets 17.4 major 隔离验证与旧 venv 清理（2026-12-28，历史记录；升级已于下一节完成）

- 契约测试：`tests/test_openai_browser.py` 新增 `CDPContract`，mock `websockets.sync.client.connect` 覆盖实际连接参数（`ws_url` 原样传入、`max_size=None`、`open_timeout=15`，不传 `additional_headers`/`headers`/`proxy`）、紧凑 JSON 收发与请求 id 匹配、`wait=False` 忽略响应、CDP 事件（OAuth 回调拦截、代理认证、失败加载记录）、超时/断开/协议/脚本异常映射与关闭吞错。审查发现连接建立失败与 `ws.send` 失败会抛原始 websockets/OSError 异常而不是 `BrowserAuthError`，调用方 `chat.py` 只捕获 `BrowserAuthError`；已最小修复为映射 `TimeoutError -> 504 browser_timeout`、其余异常 -> `502 browser_disconnected`。
- 隔离验证（本地 `/tmp` 临时 venv，未提交临时文件，未操作服务器、生产数据或密钥）：从 `wheelhouse-20261228` 安装 `requirements.lock` 的其余 22 个运行时包，`websockets` 单独安装官方 17.4 `py3-none-any` wheel（sha256 `c6bd2c9781915592b209160d0f017d4c7c82ad53075e6b0c24d2a89299e7f9e9`），另装 pytest 9.2.0。该 venv 执行 `deploy/check_lock.py --lock requirements.lock --requirements requirements.txt` 按预期仅报 `mismatch: websockets: lock requires 16.1.1, installed 17.4` 并以 1 退出。隔离环境中 `tests/test_openai_browser.py` 22 passed，后端全量 `python -m pytest tests -q` 为 988 passed、664 subtests passed、1 warning（Starlette/httpx 弃用告警，与 websockets 无关）。
- 17.4 临时 smoke（临时脚本不提交）：用 `websockets.sync.server.serve` 在本地回环起服务、`websockets.sync.client.connect` 连接，JSON 小消息回声通过、4 MiB 大消息往返通过、客户端与服务端关闭码均为 1000；另用 `app.openai_browser._CDP` 连接本地回声服务完成一次 JSON CDP 调用与关闭，结果通过，但直接调用 `connect()` 在 17.4 触发 1 次 `DeprecationWarning`（17.1 起要求优先使用 `with connect(...)` 或显式 `legacy=True`；当前锁定的 16.1.1 无此告警，且 16.1.1 尚不接受 `legacy` 参数）。
- 结论：`requirements.lock` 保持 `websockets==16.1.1`，不升级、不改共享 venv/wheelhouse。仍保留 16.1.1 的门槛：必须先在真实 Chrome + Xvfb 环境完成持久登录/OAuth 自动重登回归（含代理认证、回调拦截、TOTP 与 profile 复用），并处理 17.x 直接 `connect()` 的弃用告警（迁移为上下文管理或兼容层，同时保持对 16.1.1 可用），在隔离 venv 与活动/排空进程并存场景确认无回归且准备好回滚后，再单独更新 lock 与 wheelhouse。
- 旧 venv `.venv-prev-20261227` 清理判据：`/opt/signin-panel/.venv` 符号链接已指向 `.venv-20261228` 且新 venv 通过 `deploy/check_lock.py`、发布门禁与关键接口/首页/日志检查；服务及滚动父进程已重启并稳定运行一个完整观察窗口；确认没有活动或排空 release、父进程及 worker 仍引用 `.venv-prev-20261227`（核对 `release.sh` 状态、进程打开的路径/映射），且已无待执行的旧版本回滚；清理前确认离线 wheelhouse 保留重建旧组合与当前组合所需的全部 wheel（旧组合为 `fastapi==0.168.1`、`starlette==1.10.0`、`uvicorn==0.57.0`、`qrcode==8.2`、`opentelemetry-api==1.46.1`、`websockets==16.1.1`，其余按旧 lock；2026-12-28 已补齐旧组合 wheelhouse（服务器 `/root/wheelhouse-old-20261227`，含旧 5 包+其余锁定包共 28 个 wheel，与当前组合 wheelhouse 并存）后才清理旧 venv），同时保留数据库与配置备份。
- 清理旧 venv 后的回滚办法：若旧 venv 已删除但需回滚，使用离线 wheelhouse 按旧 release 的 `requirements.lock` 重建旧组合到新的版本化目录（如 `/opt/signin-panel/.venv-rebuild-<日期>`），用重建 venv 执行 `deploy/check_lock.py --lock <旧rev目录>/requirements.lock` 确认版本一致；把 `/opt/signin-panel/.venv` 符号链接切到该目录（或设置 `ODAI_VENV_PYTHON`），在维护窗口 `systemctl restart signin-panel.service` 让滚动父进程改用旧解释器，再执行 `bash deploy/release.sh publish <旧提交号>` 切回旧 release，最后核对首页、接口、日志与旧 lock；禁止直接在线覆盖或原地降级共享 venv。

### websockets 17.4 真实回归与升级（2026-12-28）

本节完成上节暂缓的 `websockets 16.1.1 -> 17.4` 升级，只改本地代码、测试、lock 与文档，未提交、未部署、未操作服务器/生产/真实账号凭据。

- 代码修复：`app/openai_browser.py` 的 `_CDP` 不再把 `connect()` 返回值直接当普通连接对象使用；连接时保存上下文管理器并调用其 `__enter__()` 取得连接，`close()` 调用 `__exit__(None, None, None)` 关闭并继续吞掉关闭异常。`websockets 16.1.1` 与 `17.4` 的 `ClientConnection` 均实现相同的 `__enter__/__exit__`（`__enter__` 返回自身，`__exit__` 调用 `close()`），17.4 的 `__enter__()` 会清除 `pending_legacy_warning`，因此 17.1+ 不再发“connect() must be used as a context manager”弃用告警；同时不传 `legacy` 参数（16.1.1 不接受该参数），连接调用仍精确为 `_ws_connect(ws_url, max_size=None, open_timeout=15)`。连接失败映射保持 `TimeoutError -> BrowserAuthError(504, browser_timeout)`、其余异常 -> `BrowserAuthError(502, browser_disconnected)`。全仓其他 websockets 引用仅为 FastAPI/Starlette 服务端 WebSocket 与前端原生 WebSocket，无其他 `websockets` 客户端用法。
- 新增真实 mock CDP 回归：`tests/test_openai_browser_cdp_mock.py` 使用 `websockets.sync.server.serve` 在 `127.0.0.1:0` 起本地 WebSocket 服务模拟 CDP；未安装 `websockets` 时整个测试类自动 skip。覆盖：
  - `Runtime.evaluate` / `Page.navigate` 请求 id 匹配、穿插 `Network.loadingFailed` 事件与无关 id/被忽略响应、`Fetch.requestPaused` 非回调请求的 `Fetch.continueRequest`、OAuth 回调的 `Fetch.fulfillRequest`（含响应体校验）；
  - `Fetch.authRequired` 真实线协议路径：配置 `proxy_auth` 且 `source=Proxy` 返回 `ProvideCredentials`，`source=Browser` 以及未配置凭据的 Proxy 均返回 `CancelAuth`；
  - 双向 >=1MiB 大消息：服务端返回 >1MiB 的 evaluate 结果，客户端发送 >1MiB 的 evaluate 表达式，验证 `max_size=None`；
  - 服务端主动 `ws.close(code=1011)`（请求处理中及 `poll()` 期间）与直接关闭底层 socket 的断连，均映射为 `BrowserAuthError(502, browser_disconnected)`；
  - 在 `DeprecationWarning -> error` 下建立、调用、关闭 `_CDP` 无告警。
- 本地验证证据（临时 venv 均位于 `/tmp/opencode`，未提交临时文件）：
  - 本地 `.venv` 安装 `websockets==17.4` 后：`.venv/bin/python -W error::DeprecationWarning -m pytest tests/test_openai_browser.py tests/test_openai_browser_cdp_mock.py -q` -> `28 passed`。
  - 隔离 venv `venv-lock-ws174`（Python 3.12.3，按更新后的 `requirements.lock` 从离线 wheel 安装 26 个运行时包，另装 pytest 9.2.0）：
    - `deploy/check_lock.py --lock requirements.lock --requirements requirements.txt` -> `dependency lock ok: 26 packages match (requirements.lock)`、`dependency requirements ok: 6 lower bounds satisfied (requirements.txt)`，退出码 0；
    - `-W error::DeprecationWarning` 跑 `tests/test_openai_browser.py tests/test_openai_browser_cdp_mock.py tests/test_dependency_lock.py tests/test_openai_subscription.py tests/test_model_adapters.py` -> `115 passed, 4 subtests passed`；
    - `-W error::DeprecationWarning` 跑 `tests/test_openai_app_contract.py tests/test_openai_app_e2e.py tests/test_openai_app_protocol.py tests/test_openai_router_contract.py tests/test_healthz.py` -> `86 passed, 52 subtests passed`。
  - 16.1.1 兼容验证：隔离 venv `venv-lock-httpx2`（`websockets==16.1.1`）运行同一 `-W error::DeprecationWarning` 的 `tests/test_openai_browser.py tests/test_openai_browser_cdp_mock.py -q` -> `28 passed`；两版 `ClientConnection.__enter__/__exit__` 签名与行为一致，新代码未使用 17.x 专有参数。
  - 全量后端 `tests` 参考：同一隔离 venv 运行 `pytest tests -q` 为 `1016 passed, 734 subtests passed`，另有 3 个与本改动无关的 SQLite 大夹具用例因本机 `/tmp` tmpfs 仅 512M 且已被其他临时 profile 占用而报 `database or disk is full` / `disk I/O error`；将 `TMPDIR` 指到 `/home/hatch` 下临时目录单独复跑这 3 个用例 -> `3 passed`。
- 依赖声明：`requirements.txt` 没有 `websockets` 直接下限（浏览器自动重登是可选运行时能力，由完整 lock 固定版本即可），本次不新增直接依赖行，直接依赖集合仍为 6 项；`requirements.lock` 由 `websockets==16.1.1` 更新为 `websockets==17.4`，`tests/test_dependency_lock.py` 的精确版本表同步为 `17.4`。
- 服务器离线 wheel 安装与回滚（以下为待执行步骤，本次未登录服务器、未改共享 venv/wheelhouse）：
  1. 在联网构建机下载并核对 `websockets-17.4-cp312-cp312-manylinux` wheel，放入独立新增目录，保留旧 wheelhouse 不动（旧 wheelhouse 中的 `websockets-16.1.1-cp312-cp312-manylinux...whl` 供回滚）：
     ```sh
     mkdir -p wheelhouse-add-ws174-20261228
     python3 -m pip download --no-deps --only-binary=:all: \
       --dest wheelhouse-add-ws174-20261228 websockets==17.4
     ls wheelhouse-add-ws174-20261228
     # 目标文件：websockets-17.4-cp312-cp312-manylinux1_x86_64.manylinux_2_28_x86_64.manylinux_2_5_x86_64.whl
     sha256sum wheelhouse-add-ws174-20261228/websockets-17.4-*.whl
     # 校验值：9ae1429ee9e52b139167ed0169757806a27ed7307e942e8c62037a9184e9843b
     ```
     将新增目录传到服务器并再次核对 sha256；旧 wheelhouse 保持完整（含 `websockets-16.1.1` cp312 manylinux wheel 及 lock 中其余旧包）。
  2. 在服务器创建独立版本化 venv，仅从离线 wheel 安装新 `requirements.lock`（旧 wheelhouse 提供其余锁定包，新增目录提供 17.4 wheel）：
     ```sh
     OLD_WHEELHOUSE=/root/wheelhouse-20261228   # 按服务器实际路径，保留 websockets-16.1.1
     NEW_WHEELHOUSE=/root/wheelhouse-add-ws174-20261228
     NEW_VENV=/opt/signin-panel/.venv-YYYYMMDD
     python3 -m venv "$NEW_VENV"
     "$NEW_VENV/bin/python" -m pip install --no-index \
       --find-links "$OLD_WHEELHOUSE" --find-links "$NEW_WHEELHOUSE" \
       --only-binary=:all: -r requirements.lock
     ```
  3. 在切换前用新 venv 验证 lock、版本与回归测试（pytest 可从 `.gate-packages` 提供）：
     ```sh
     "$NEW_VENV/bin/python" deploy/check_lock.py --lock requirements.lock --requirements requirements.txt
     "$NEW_VENV/bin/python" -c "import importlib.metadata; print(importlib.metadata.version('websockets'))"
     PYTHONPATH=/opt/signin-panel/.gate-packages "$NEW_VENV/bin/python" -W error::DeprecationWarning \
       -m pytest tests/test_openai_browser.py tests/test_openai_browser_cdp_mock.py -q
     ```
     预期 `websockets` 输出 `17.4`，`check_lock.py` 输出 26 个包匹配、6 个直接依赖下限满足并以 0 退出，两个测试文件无弃用告警通过。
  4. 通过后按标准流程把 `/opt/signin-panel/.venv` 符号链接（或 `ODAI_VENV_PYTHON`）指向 `$NEW_VENV`，在维护窗口重启 `signin-panel.service`，再执行 `bash deploy/release.sh publish <新提交号>`，核对首页、接口与日志。
  5. 回滚：
     - 首选：保留上一版本化 venv 与旧 wheelhouse，把 `/opt/signin-panel/.venv` 符号链接（或 `ODAI_VENV_PYTHON`）切回旧 venv，在维护窗口重启服务并 `bash deploy/release.sh publish <旧提交号>`；旧 lock 要求 `websockets==16.1.1` 与旧 venv 匹配，无需卸载任何包（新代码本身也兼容 16.1.1，不会阻塞代码回滚）。
     - 若旧 venv 已删除需要重建：用旧 wheelhouse（内含 `websockets-16.1.1` cp312 manylinux wheel）按旧 release 的 `requirements.lock` 新建版本化 venv：
       ```sh
       OLD_VENV=/opt/signin-panel/.venv-rebuild-YYYYMMDD
       python3 -m venv "$OLD_VENV"
       "$OLD_VENV/bin/python" -m pip install --no-index \
         --find-links "$OLD_WHEELHOUSE" --only-binary=:all: \
         -r <旧 release 目录>/requirements.lock
       "$OLD_VENV/bin/python" deploy/check_lock.py \
         --lock <旧 release 目录>/requirements.lock \
         --requirements <旧 release 目录>/requirements.txt
       "$OLD_VENV/bin/python" -c "import importlib.metadata; print(importlib.metadata.version('websockets'))"
       ```
       确认 `websockets` 为 `16.1.1` 且旧 lock 校验通过后，把 `/opt/signin-panel/.venv` 指回该目录，在维护窗口 `systemctl restart signin-panel.service` 并 `bash deploy/release.sh publish <旧提交号>`。不要在线覆盖或原地降级正在被活动/排空进程引用的共享 venv；若维护窗口停止所有引用后必须原地恢复旧组合，也须仅按旧 wheelhouse 重装旧 lock 并用旧 `check_lock.py` 复核通过。

隔离测试用 .venv/bin/python deploy/check_rolling.py，使用临时目录和本机随机端口。

## 前端依赖安全审计与漏洞治理（2026-12-27）

审计与升级复验基线为 `frontend/package-lock.json`。升级前为 230 个物理包（224 条 `resolved` 指向 `https://registry.npmjs.org/` 且带 `sha512` integrity；其余 6 条是 `@tailwindcss/oxide-wasm32-wasi` 的 `inBundle` 可选包，无 `resolved`/`integrity` 字段，也不存在 git/http 直链）。升级后为 236 个物理包：230 条 `resolved` 全部指向官方 registry 且带 `sha512` integrity，仍为同 6 条 `inBundle` 可选包、无 git/http 直链。`npm ci` 后 `frontend/node_modules/.package-lock.json` 的 168 个已安装条目与 lock 版本一致（其余为其它平台的可选包，在 linux-x64 不安装，属正常）。

### 数据源与覆盖范围

- `cd frontend && npm audit --json`（官方 `https://registry.npmjs.org/`）：失败。升级后复跑 POST `/-/npm/v1/security/audits/quick` 返回 `403 Forbidden - policy_denied`（`x-hatch-policy: zz_managed_internal_spaces_package_registries`；上一轮记录为 407/403），未取得漏洞报告。
- `npm audit --registry=https://registry.npmmirror.com --json`：失败。镜像 audit 端点在本环境经代理同样不可用（上一轮返回 407），未取得报告。
- 直接调用 OSV `query`/`querybatch` 需要 POST；本环境 POST 被拦截/超时，GET 访问 `/v1/query` 返回 `405`，因此未能直接完成 OSV 批量查询；OSV 单条详情 `GET /v1/vulns/{id}` 可用。
- `npm audit --offline --json` 虽退出 0 且输出 0 漏洞，但 npm 日志显示 `silly audit report null`（未命中任何本地缓存审计数据），属于空报告；**不能**据此宣称 0 漏洞或已覆盖。
- 实际成功数据源：deps.dev v3 API `GET https://api.deps.dev/v3/systems/npm/packages/{package}/versions/{version}` 对升级后 lock 内全部 236 个唯一 `name@version` 逐包查询 `advisoryKeys`（236/236 成功、0 错误、0 命中；其中生产依赖 85 个 0 命中、开发依赖 151 个 0 命中）；若有命中项再用 OSV `GET /v1/vulns/{id}` 获取详情。deps.dev 的 `advisoryKeys` 对应 OSV/GHSA 数据；该覆盖范围为 lockfile 全量包，但不等于 npm audit 官方端点，不宣称官方 audit 端点通过。

### 漏洞清单与升级结果

升级前共命中 2 个包、10 条 advisory，全部为 devDependency（生产依赖 0 命中）：`vite@5.4.21` 9 条（含 Critical `GHSA-p4f5-76q4-ffq7` 与 High `GHSA-587h-7wmj-h5pm`，修复版本均在 `>=6.4.6` 的 6.x/7.x/8.x）；`esbuild@0.21.5` 1 条 Moderate `GHSA-67mh-4wv8-2f99`（修复版本 0.25.0，超出 Vite 5 的 `^0.21.3` 依赖范围）。两者均为 devDependency，不进入生产静态构建产物。

本轮实际升级（只改前端依赖、构建产物和本文档）：

| 包 | 升级前 | 升级后 | 说明 |
| --- | --- | --- | --- |
| vite | 5.4.21 | 6.4.6 | 6.x 最新修复版（`package.json` 声明 `^6.4.6`，未跳 7/8） |
| esbuild | 0.21.5 | 0.25.12 | 随 Vite 6 的 `esbuild ^0.25.0` 正常解析，全部 `@esbuild/*` 平台可选包同步到 0.25.12，无需 override |
| @vitejs/plugin-react | 4.7.0 | 4.7.0 | peer 已支持 `vite ^4.2\|\|^5\|\|^6\|\|^7`，无需升级；npm 最新版要求 Vite 8 |
| @tailwindcss/vite | 4.3.5 | 4.3.5 | peer 已支持 `vite ^5.2.0\|\|^6\|\|^7\|\|^8`，无需升级 |

Vite 6.4.6 同时新增/解析传递依赖 `fdir 6.5.0`、`picomatch 4.0.7`、`tinyglobby 0.2.17`；`rollup 4.71.1`（满足 `^4.34.9`）、`postcss 8.5.35` 等其余锁定版本不变。升级后 deps.dev 全量复查 236 个包 0 命中，vite/esbuild 命中已清零，生产依赖仍为 0 命中；前端暂缓项：无。后端 `websockets 17.4` major 暂缓项见上文，未在本轮处理。

### 验证与复跑

本轮实际验证：

- `cd frontend && npm ci` 真实安装成功（非 dry-run，从官方 registry 拉取并校验 integrity）；安装后版本为 `vite 6.4.6`、`esbuild 0.25.12`、`@esbuild/linux-x64 0.25.12`、`@vitejs/plugin-react 4.7.0`、`@tailwindcss/vite 4.3.5`，`node_modules/.package-lock.json` 已安装条目与 lock 版本一致（0 处不一致）。
- `npm run build` 成功，更新 `static/app` 与 `static/app/build-manifest.json`（fingerprint `99998df5434e730349776427b709f809c555057ad057311acdc61b52adde530b`）。
- `python3 deploy/check_bundle_budget.py` 通过：首屏 JS `431464/472425` B（升级前 `429634` B，+1830 B，仍在预算内），最大单 chunk `static/app/assets/index-87g2UCAb.js` `288045/315784` B（升级前 `287233` B，+812 B，仍在预算内）。
- `node --test frontend/src/openaiAccount.test.mjs frontend/test/*.test.mjs frontend/tests/*.test.mjs tests/*.test.mjs`：70 passed / 0 failed。
- `.venv/bin/python deploy/check_release.py --root . --skip-tests`：PASS（前端指纹、index 资源引用、bundle 预算、`import app.main`；系统 `python3` 缺少 httpx，应使用项目 `.venv/bin/python`）。相关门禁测试 `.venv/bin/python -m pytest tests/test_bundle_budget.py tests/test_release_gate.py tests/test_dependency_lock.py -q`：43 passed、4 subtests passed。
- 本轮未改后端代码，未跑后端全量 pytest，未提交、未部署。

有网络访问 `registry.npmjs.org` 时优先复跑官方审计（失败时不得用 `--offline` 空报告替代）：

```sh
cd frontend
npm audit --json
```

当前环境官方/镜像 audit 端点和 OSV POST 不可用，可用 deps.dev 逐包查询作为可重复的替代核查（本轮实测 236/236 成功、0 错误、0 命中）：

```sh
cd frontend
python3 - <<'PY'
import json
import urllib.parse
import urllib.request

lock = json.load(open("package-lock.json"))["packages"]
seen = {}
for path, meta in lock.items():
    if not path or not meta.get("version") or meta.get("link"):
        continue
    name = path.rsplit("node_modules/", 1)[-1]
    seen[(name, meta["version"])] = bool(meta.get("dev"))

hits = {}
for (name, version), dev in sorted(seen.items()):
    url = "https://api.deps.dev/v3/systems/npm/packages/%s/versions/%s" % (
        urllib.parse.quote(name, safe="@"),
        urllib.parse.quote(version, safe=""),
    )
    with urllib.request.urlopen(url, timeout=30) as resp:
        keys = [item["id"] for item in json.load(resp).get("advisoryKeys", [])]
    if keys:
        hits["%s@%s" % (name, version)] = {"dev": dev, "advisoryKeys": keys}
print(json.dumps({"queried": len(seen), "hits": hits}, indent=2))
PY
curl -fsS https://api.osv.dev/v1/vulns/<GHSA-ID>
```

前端构建、预算和测试复跑命令：

```sh
cd frontend
npm ci
npm run build
cd ..
python3 deploy/check_bundle_budget.py
python3 deploy/perf_report.py
node --test frontend/src/openaiAccount.test.mjs frontend/test/*.test.mjs frontend/tests/*.test.mjs tests/*.test.mjs
.venv/bin/python deploy/check_release.py --root . --skip-tests
.venv/bin/python -m pytest tests/test_bundle_budget.py tests/test_release_gate.py tests/test_dependency_lock.py -q
```

## 发布门禁

`release.sh publish` 在保留依赖锁校验后、创建 candidate 并 reload 之前，会运行目标 release 内的 `deploy/check_release.py --root "$dest"`。门禁失败以退出码 1 中止发布，不会 reload 服务，也不会修改 active。`stage` 与 `init` 不运行门禁。门禁依次执行：

1. 前端一致性：按 `deploy/frontend_fingerprint.py` 的规则重算 `frontend` 源码指纹并与 `static/app/build-manifest.json` 比对，同时检查 `static/app/index.html` 引用的 `/static/app/assets/*` 文件均存在。指纹覆盖 `frontend/src` 全部文件以及 `package.json`、`package-lock.json`、`vite.config.js`、`index.html`（相对 frontend 根目录的 POSIX 路径按 UTF-8 排序、原始字节计算）；Vite 构建通过 `frontend/build-manifest.mjs` 用相同算法写入 manifest。随后由 `deploy/check_bundle_budget.py` 检查首屏 JS（index.html 的 script + modulepreload JS）合计与单个 JS/CSS chunk 体积上限；单个 chunk 只统计 `static/app/build-manifest.json` 的 assets 列表中的当前构建文件（manifest 缺失或无法解析时回退扫描 assets 全量），避免发布时保留的旧版 chunk 造成误杀；超限时失败并打印各文件大小。
2. 后端全量测试：使用 `ODAI_GATE_PYTHON` 指定的解释器（默认当前门禁解释器）运行 `-m pytest tests -q`，子进程使用临时 `SIGNIN_PANEL_DATA_DIR` 与临时 `HOME`，超时 `ODAI_GATE_TIMEOUT_SEC` 默认 900 秒。
3. 快速导入检查：在同一临时数据目录下执行 `python -c "import app.main"`。

门禁解释器按 `ODAI_GATE_PYTHON`、`ODAI_VENV_PYTHON`、`/opt/signin-panel/.venv/bin/python` 的顺序选择。服务器生产 venv 没有 pytest 也没有 pip/ensurepip，需要一次性用有 pip 的机器准备测试依赖包目录：

```sh
python3 -m pip install --target gate-packages pytest==9.2.0
chmod -R a+rX gate-packages
# 将 gate-packages 拷贝到服务器后放置为 /opt/signin-panel/.gate-packages
```

`release.sh` 检测到 `/opt/signin-panel/.gate-packages` 存在时会把该目录前置到门禁子进程的 `PYTHONPATH`。pytest 不可用时门禁 fail closed（退出 1 并提示），不会静默跳过。

排查门禁失败时，先看输出中的 `[gate] 1/3`、`2/3`、`3/3` 步骤日志，也可在服务器手动复现（替换提交号）：

```sh
sudo env PYTHONPATH=/opt/signin-panel/.gate-packages \
  /opt/signin-panel/.venv/bin/python \
  /opt/signin-panel-releases/<rev>/deploy/check_release.py \
  --root /opt/signin-panel-releases/<rev>
```

- 指纹不一致或资源缺失：前端源码改过但未重新构建；在 `frontend` 执行 `npm run build`，提交新的 `static/app`（含 `build-manifest.json`）。
- 提示 pytest 不可用：确认 `/opt/signin-panel/.gate-packages` 已正确拷贝并可读，或通过 `ODAI_GATE_PYTHON` 指定带 pytest 的解释器。
- 后端测试失败：按日志复现失败的测试，核对依赖锁与运行环境；不要通过降低门禁绕过。
- `import app.main` 失败：检查共享 venv 依赖、配置与临时数据目录权限。

`--skip-tests` 仅用于本地演练门禁脚本，`release.sh` 永远不会传入该参数，服务器发布不要使用。

## systemd 沙箱

`deploy/signin-panel-sandbox.conf` 是可选的 systemd drop-in，以专用系统用户 `odai:odai` 运行服务（`User=odai`、`Group=odai`），并用 `ProtectSystem=strict` 限制只允许写 `/opt/signin-panel/data` 与 `/opt/signin-panel-releases`，隔离 `/tmp` 和 `/dev`，清空 capability，并禁止提权、内核/时钟/主机名修改和实时调度。Chromium/Xvfb 需要可写 HOME，drop-in 设置 `Environment=HOME=/opt/signin-panel/data/home`（位于可写数据目录内）；`ProtectHome=true` 下 `/root`、`/home` 和 `/run/user` 不可见。共享 venv 与 release 代码只读访问；Chromium 启动参数已包含 `--no-sandbox --disable-setuid-sandbox --disable-gpu --disable-dev-shm-usage`，profile 位于可写的 `data/chatgpt-profiles`，因此不禁用这些功能。未启用 `PrivateUsers`、`MemoryDenyWriteExecute`、`SystemCallFilter`，避免破坏 Chromium/V8 JIT、cffi 或造成难排查的浏览器登录失败。`EnvironmentFile=/etc/odai/openai.env` 由 systemd 在进入服务沙箱前读取，不受影响。`release.sh` 暂存目录 `mv` 为 release 后若系统存在 `odai` 用户会 `chown -R odai:odai` 新 release，保证降权服务可读；本地无该用户时跳过。

### 安装与生效

1. 确认 `/opt/signin-panel/data` 与 `/opt/signin-panel-releases` 存在，并在维护窗口操作。
2. 在服务器创建无登录 shell 的系统用户与组（若已存在可跳过）：

   ```sh
   sudo useradd --system --no-create-home --shell /usr/sbin/nologin odai
   ```

3. 调整数据目录、发布目录所有权并准备可写 HOME：

   ```sh
   sudo chown -R odai:odai /opt/signin-panel/data /opt/signin-panel-releases
   sudo install -d -m 0700 -o odai -g odai /opt/signin-panel/data/home
   ```

   确认共享 `/opt/signin-panel/.venv` 及 `/opt/signin-panel` 父目录对 `odai` 可遍历、可读、可执行（例如 `chmod o+rx` 或按组授权，避免放开写权限）。`/opt/signin-panel-releases` 顶层需要 `odai` 可写以更新 `active`/`.draining` 等符号链接，已有文件由 `release.sh` 在新建时 `chown` 给 `odai`。
4. 安装 drop-in 并重载、重启：

   ```sh
   sudo install -d -m 0755 /etc/systemd/system/signin-panel.service.d
   sudo install -m 0644 deploy/signin-panel-sandbox.conf /etc/systemd/system/signin-panel.service.d/sandbox.conf
   sudo systemd-analyze verify /etc/systemd/system/signin-panel.service
   sudo systemctl daemon-reload
   sudo systemctl restart signin-panel.service
   ```

### 验证

```sh
systemctl status signin-panel.service --no-pager
systemctl cat signin-panel.service
systemctl show signin-panel.service \
  -p User -p Group -p Environment -p NoNewPrivileges -p PrivateTmp -p ProtectSystem -p ProtectHome \
  -p PrivateDevices -p ProtectKernelTunables -p ProtectKernelModules \
  -p ProtectControlGroups -p ProtectHostname -p ProtectClock -p RestrictSUIDSGID \
  -p LockPersonality -p RestrictRealtime -p SystemCallArchitectures \
  -p CapabilityBoundingSet -p ReadWritePaths -p UMask

pid=$(systemctl show -p MainPID --value signin-panel.service)
sudo grep -E '^(NoNewPrivs|CapInh|CapPrm|CapEff|CapBnd|CapAmb|Uid|Gid):' /proc/$pid/status
systemd-analyze security signin-panel.service
curl -fsS http://127.0.0.1:18081/ >/dev/null && echo 'health ok'
sudo journalctl -u signin-panel.service -n 100 --no-pager
```

核对 `User=odai`、`Group=odai`、`Environment` 中 `HOME=/opt/signin-panel/data/home`、`NoNewPrivs: 1`、`CapEff`/`CapPrm`/`CapBnd` 为全 0（或 `systemctl show` 中 `CapabilityBoundingSet=` 为空）、`ProtectSystem=strict`、`ReadWritePaths` 包含 data 与 releases、`UMask=0077`，并检查首页、接口和日志。使用浏览器自动重登时，在维护窗口验证一次 profile 写入与登录流程；发布流程也应在窗口内试跑 `bash deploy/release.sh publish <提交号>` 并确认 active 切换、排空和清理正常。若需检查服务命名空间内的挂载，可在 root shell 执行 `nsenter -t "$pid" -m -- grep -E ' /opt/signin-panel/(data|releases) ' /proc/self/mountinfo`。

### 回滚

移除 `User=`/`Group=`/`Environment=HOME=...` 三行恢复 root 运行，或删除整个 drop-in 后重载并重启：

```sh
sudo rm -f /etc/systemd/system/signin-panel.service.d/sandbox.conf
sudo systemctl daemon-reload
sudo systemctl restart signin-panel.service
systemctl show signin-panel.service -p User -p Group -p ProtectSystem -p ReadWritePaths -p UMask
```

若只回滚降权，可编辑 drop-in 删除 `User=`、`Group=` 与 `Environment=HOME=...` 三行后重载重启；`data` 与 releases 文件属主为 `odai` 不影响 root 服务读写。确认输出恢复默认值（`User=root` 或空），检查服务状态、首页、接口与日志。

### 降权说明

降权已启用：服务以 `User=odai`/`Group=odai` 运行，`HOME=/opt/signin-panel/data/home` 位于 `ReadWritePaths` 内。发布脚本以 root 执行时会对新建 release 执行 `chown -R odai:odai`（失败中止发布；本地不存在 `odai` 用户时跳过），确保新 release 对降权服务可读；原有清理与旧 release 保留逻辑不变。后续如需调整，应保持 data/releases 属主一致并在维护窗口验证发布、回滚、排空、清理、Chromium 重登与 SQLite 写入。

## 计费一致性只读对账

`deploy/reconcile_billing.py` 以 `mode=ro` + `PRAGMA query_only=ON` 打开本地或生产副本 `panel.db`，只输出聚合计数/金额/状态，不输出用户明细、Key 或凭据：

```sh
python deploy/reconcile_billing.py --db /path/to/panel.db
python deploy/reconcile_billing.py --db /path/to/panel.db --format json
python deploy/reconcile_billing.py --db /path/to/panel.db --format both
```

默认输出人读摘要；`--format json` / `--json` 输出结构化报告；`--now <epoch>` 可固定过期/到期判定时间。退出码：`0` 全部 ok，`1` 有 warn 无 fail，`2` 有 fail，`3` 文件/读取错误。可在 Python 中调用 `app.billing_audit.collect_report(db_path, now=...)` 获取同一结构化报告。核查范围包括预扣 hold 与结算、usage_logs、退款冲正、hosting_ledger（状态合计/到期未入账/分成比例与 usage 扣费/冲正对应）以及钱包余额与可观测流水守恒（历史无流水等不可对平原因会在报告 `caveats` 与 `reason` 中明确标注）。

### 历史零扣费与缺 snapshot 治理口径

本节记录只读聚合溯源结论与长期对账口径；不改变任何历史账目金额，不补扣，不追溯手工调整。

#### 溯源分类结论（聚合）

- 74 行零扣费：全部发生在 2026-12-18，模型为 `deepseek-flash`，状态码均为 2xx 且有用量（prompt 合计约 1577 万），`price_snapshot` 存在且 `sale`/`cost` 各价全为 0、`market` 价为正，`pricing_source=optimal`、`billing_mode=cost`、`meter.credits=0`。该类为历史零售价配置下按当时规则零扣费，不是缺 snapshot，也不是结算 bug；钱包守恒已对平。按“不补扣、不改历史金额”原则保留原样。
- 150 行缺 snapshot：2026-12-16/17 共 127 行（snapshot 功能首行时间为 2026-12-17 22:01，此前成功行正常扣费只是无快照）；2026-12-18 失败行 4 行；2026-12-22 `hy4flash` 422 失败行 19 行。所有成功且缺 snapshot 的行均在 snapshot 功能上线前，属于历史缺口；失败行缺快照单独归类。均不补写快照、不改金额。
- 过期 hold：历史上存在 1 个已过期 `gateway_charge_holds`（0.0244 OD）长期残留。原过期清理只在新 reserve 时顺带执行，无新请求时会一直残留并影响对账 holds 判定；余额口径本就排除过期 hold，无资金影响。`hosting_budget_holds` 同样只有按账号 reserve 时清理；预算/并发口径只统计 `expires_at > now` 的未过期 hold，删除过期行不影响预算口径。

#### 对账分层口径

- `success_with_zero_cost`：
  - `positive_price_rows > 0` 仍判定 `fail`（2xx、有用量、零扣费但 snapshot 售价为正，视为当前少扣回归）。
  - `zero_sale_positive_market_rows` 统计 snapshot `sale`/`cost` 各价全零而 `market` 为正的行；属于历史零售价配置、按规则零扣费、不补扣，不触发告警。
  - `zero_cost_no_snapshot_rows > 0` 或 `zero_cost_unpriced_snapshot_rows > 0` 判定 `warn`（历史缺快照/未定价需人工确认，不等同于当前少扣）；零 token、零价/免费快照与免费模型单独计数，保持 `ok`。
- `price_snapshot_presence`：以库中首个非空 `price_snapshot` 的 `created_at` 为 era 起点（库中无任何非空 snapshot 时所有成功缺失均归 before）。`invalid_json_rows > 0` 判定 `fail`；`missing_success_after_snapshot_era > 0` 判定 `warn`（上线后成功行缺快照的新回归信号）；仅 `missing_success_before_snapshot_era` 与 `missing_failure_rows` 缺失时判定 `ok`，但三项指标仍全量展示。
- `expired_gateway_holds` / `expired_hosting_holds`：按过期时长分层，`expired_within_grace_*`（过期 ≤1 小时）判定 `warn`，`expired_beyond_grace_*`（过期 >1 小时）判定 `fail`；gateway 与 hosting 两处口径一致，指标同时保留总数、宽限内/外计数与金额。

#### 过期 hold 周期清理

`app/retention.py` 提供批量过期 hold 清理（`gateway_charge_holds` 与 `hosting_budget_holds` 的 `expires_at <= now`），按短事务分批执行，表不存在或单表 SQLite 错误容错；`app/scheduler.py` 以独立小时槽节流（`HOLD_CLEANUP_INTERVAL = 3600`，不增加每分钟负担）调用，异常仅记录 warning、不中断 scheduler tick。`run_retention` 的 expiry 表集合也包含这两张 hold 表，数据保留管理页可查看其策略与清理结果。正常周期清理下过期残留不应超过 1 小时宽限。
