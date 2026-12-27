# 网关滚动发布

仅适用于 Linux、单机共享数据目录、兼容当前 Uvicorn 的版本。父进程保留端口，候选进程先在回环地址执行应用启动和首页检查。通过后启动公网监听，再通知旧进程停止接收并排空请求。交接瞬间两个版本可能同时接收。健康检查失败保留原进程，不回滚数据库。

## 首次启用

1. 在构建机运行前端构建并提交 static/app 与对应源码。检查目标提交、数据备份、内存及依赖。发布脚本只导出已提交的文件，不构建前端。
2. 在 /opt/signin-panel 执行 bash deploy/release.sh init <提交号>。只初始化一次。核对现有服务的用户、环境变量、数据目录和虚拟环境。
3. 在维护窗口把 signin-panel.conf 安装为 /etc/systemd/system/signin-panel.service.d/rolling.conf，执行 systemctl daemon-reload。现有单进程无法交出监听端口，待流量排空后首次重启 signin-panel.service，再核对首页、接口、日志和定时任务。

## 后续发布

运行 bash deploy/release.sh publish <提交号>。回滚使用相同命令指定旧提交。不要使用 restart。检查 /opt/signin-panel-releases/active 和 journalctl -u signin-panel。上次排空未结束时发布会被拒绝，确认后再试。保留活动、排空及回滚版本，按磁盘余量清理其他目录。旧版资源会复制到新目录以支持已打开的页面。

虚拟环境共享，禁止在线覆盖依赖。依赖、父进程逻辑、服务配置变更需要单独维护。数据库迁移必须前后兼容。进程内会话、限流、实时推送不共享，WebSocket 需要重连。排空不设强制超时，卡住时检查长请求。定时任务及对账通过共享目录文件锁交接。

## 依赖锁定与虚拟环境升级

`/opt/signin-panel/.venv` 由 active、candidate 及排空中的旧版本共享。在线执行 `pip install -U` 或覆盖包会立即影响仍在运行的旧进程，并让旧版本回滚时缺少匹配依赖；`release.sh` 对 `requirements.txt` 的 `cmp` 只防止活动版本存在时直接改动下限清单，不能发现 venv 中实际版本的漂移。`requirements.lock` 锁定生产环境全量依赖（含传递依赖）的精确版本，`deploy/check_lock.py` 用当前解释器的 `importlib.metadata` 与 lock 比对，缺失或版本不一致都会失败，额外的开发包不影响结果。`release.sh publish` 在切换前使用 `ODAI_VENV_PYTHON`（默认 `/opt/signin-panel/.venv/bin/python`）运行目标 release 目录内的 `deploy/check_lock.py`，失败会中止发布并提示；解释器路径不存在时只告警跳过，便于本地/测试环境使用，stage 与 init 不执行该校验。

标准升级流程：

1. 只修改 `requirements.txt` 中直接依赖的下限并先提交待发布代码，不直接改动共享 venv。
2. 在服务器新建独立 venv 目录（例如 `/opt/signin-panel/.venv-YYYYMMDD`），按 `requirements.txt` 安装并验证启动、首页和关键接口；记录该 venv 中全部运行时依赖的实际版本（可用其 `pip freeze` 后去掉 pytest 等开发/测试工具及 pip/setuptools/wheel），写入 `requirements.lock`。
3. 用新 venv 执行 `.venv-YYYYMMDD/bin/python deploy/check_lock.py --lock requirements.lock`，确认退出码为 0 后提交新的 `requirements.lock`（`requirements.txt` 的下限声明保持不变）。
4. 发布时通过稳定路径 `/opt/signin-panel/.venv`（指向版本化目录的符号链接，或同步设置 `ODAI_VENV_PYTHON`）指向新 venv，准备新 release；在维护窗口内重启 `signin-panel.service` 让滚动父进程也改用新解释器，再执行 `bash deploy/release.sh publish <提交号>`，由发布脚本的 lock 校验兜底，最后核对首页、接口和日志。

回滚时保留旧 venv 目录不要删除：把 `/opt/signin-panel/.venv` 切回旧 venv 目录（或设置 `ODAI_VENV_PYTHON`），在维护窗口重启服务，并用 `release.sh publish <旧提交号>` 切回对应 release。不要删除仍可能被活动或排空进程使用的 venv；确认没有进程引用且新版本稳定后再清理旧目录。

隔离测试用 .venv/bin/python deploy/check_rolling.py，使用临时目录和本机随机端口。
