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

## systemd 沙箱

`deploy/signin-panel-sandbox.conf` 是可选的 systemd drop-in，在保持当前 `User=root` 不变的前提下收缩服务权限：`ProtectSystem=strict` 只允许写 `/opt/signin-panel/data` 与 `/opt/signin-panel-releases`，隔离 `/tmp` 和 `/dev`，清空 capability，并禁止提权、内核/时钟/主机名修改和实时调度。共享 venv 与 release 代码只读访问；Chromium 启动参数已包含 `--no-sandbox --disable-setuid-sandbox --disable-gpu --disable-dev-shm-usage`，profile 位于可写的 `data/chatgpt-profiles`，因此不禁用这些功能。未启用 `PrivateUsers`、`MemoryDenyWriteExecute`、`SystemCallFilter`，避免破坏 Chromium/V8 JIT、cffi 或造成难排查的浏览器登录失败。`EnvironmentFile=/etc/odai/openai.env` 由 systemd 在进入服务沙箱前读取，不受影响。

### 安装与生效

1. 确认 `/opt/signin-panel/data` 与 `/opt/signin-panel-releases` 存在，并在维护窗口操作。
2. 安装 drop-in 并重载、重启：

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
  -p User -p NoNewPrivileges -p PrivateTmp -p ProtectSystem -p ProtectHome \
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

核对 `NoNewPrivs: 1`、`CapEff`/`CapPrm`/`CapBnd` 为全 0（或 `systemctl show` 中 `CapabilityBoundingSet=` 为空）、`ProtectSystem=strict`、`ReadWritePaths` 包含 data 与 releases、`UMask=0077`，并检查首页、接口和日志。使用浏览器自动重登时，在维护窗口验证一次 profile 写入与登录流程；发布流程也应在窗口内试跑 `bash deploy/release.sh publish <提交号>` 并确认 active 切换、排空和清理正常。若需检查服务命名空间内的挂载，可在 root shell 执行 `nsenter -t "$pid" -m -- grep -E ' /opt/signin-panel/(data|releases) ' /proc/self/mountinfo`。

### 回滚

删除 drop-in 后重载并重启：

```sh
sudo rm -f /etc/systemd/system/signin-panel.service.d/sandbox.conf
sudo systemctl daemon-reload
sudo systemctl restart signin-panel.service
systemctl show signin-panel.service -p ProtectSystem -p ReadWritePaths -p UMask
```

确认输出恢复默认值，检查服务状态、首页、接口与日志。

### User 降权评估

**结论：本轮不写 `User=`，先以 root 加沙箱 drop-in 上线并验证；降权作为后续单独变更评估和灰度，不混入本 drop-in。**

前置条件：

1. **建系统用户与组。** 例如创建无登录 shell 的系统用户 `signin-panel`（`useradd --system --user-group --no-create-home --shell /usr/sbin/nologin signin-panel`），不要复用交互用户。
2. **数据目录所有权。** `chown -R signin-panel:signin-panel /opt/signin-panel/data`，并确认数据库、WAL、`chatgpt-profiles` 等现有文件均为该用户可读写；其中敏感目录保持 `0700`、文件保持 `0600`。`odai-backup.service` 仍以 root 运行，可继续读取这些文件。
3. **发布目录与共享 venv。** `/opt/signin-panel-releases` 必须允许服务用户在顶层创建/替换 `.next`、`active`、`.draining`，并能读取所有活动、候选与排空中的 release 文件；共享 `/opt/signin-panel/.venv` 与 `/opt/signin-panel` 父目录只需对该用户可遍历、可读、可执行（例如 `chmod o+rx` 或按组授权，避免放开写权限）。
4. **HOME。** `ProtectHome=true` 下 `/root`、`/home` 和 `/run/user` 均不可见，不能依赖默认家目录。创建 `chown signin-panel:signin-panel /opt/signin-panel/data/home`（`0700`）并在降权 drop-in 中设置 `Environment=HOME=/opt/signin-panel/data/home`，保证 Chromium/Xvfb 及临时缓存有可写 HOME；`EnvironmentFile` 仍由 systemd 以 root 读取。
5. **publish 以 root 运行的兼容性。** `deploy/release.sh publish` 当前以 root 执行且脚本内 `umask 077`，`git archive | tar` 解出的 release 目录及文件为 root 所有且通常不可被非 root 读取，`.publish` 锁文件也由 root 独占；同时滚动进程需要非 root 身份改写 releases 顶层符号链接。降权前必须调整发布流程（例如让发布归档对服务组可读/可执行、为 releases 顶层配置共享组写权限并处理 `.publish` 锁，或调整发布工具的运行身份与权限），并在隔离环境与维护窗口验证 `publish`、回滚、排空、清理以及失败候选不破坏活动服务。不能只在一次安装后 `chown` 了事，因为每次发布都会生成新目录和文件。
6. **其余核对。** 监听 127.0.0.1:18081 是非特权端口，`CapabilityBoundingSet=` 空集可保持；确认降权后 `PrivateUsers` 仍不启用，验证 Chromium 自动重登、SQLite 写入、滚动发布和备份恢复。满足以上条件后，再新增单独的用户降权配置并在维护窗口切换。
