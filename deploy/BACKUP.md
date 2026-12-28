# 数据库自动备份

`deploy/backup_db.py` 使用 Python 标准库和 SQLite 在线备份 API（`Connection.backup`）备份 `panel.db` 与存在时的 `community.sqlite`，无需停止服务。备份默认写入 `/root/odai-backups/auto/<YYYYMMDD-HHMMSS>/`，每个目录包含数据库副本与 `manifest.json`（备份时间、文件名、大小、sha256）。备份完成后对副本执行 `PRAGMA integrity_check`，失败会删除该份备份目录并非零退出，不会留下半成品。

备份成功后脚本会 best-effort 在数据目录写入 `.last-backup.json` 标记（时间戳与文件清单，不含备份路径或凭据，权限 `644` 以便服务用户读取）；标记写入失败只输出 warning，不会使备份失败。标记路径可用环境变量 `ODAI_BACKUP_MARKER` 覆盖（`backup_db.py` 与 `/healthz` 读取同一个变量）。`/healthz` 的 `checks.backup` 返回 `{ok, age_sec}`：标记缺失或不可读时两者均为 `null` 且不降级（兼容旧部署），36 小时内 `ok=true`，超过 36 小时 `ok=false` 并使整体 `status=degraded`（仍返回 HTTP 200）；响应不泄露路径。启用可选的备份加密或异地副本时，标记会额外包含 `encrypted`/`encryption` 或 `offsite` 字段（见下文），不影响未配置部署的原有结构与行为。

## 安装定时任务

在服务器的 `/opt/signin-panel` 目录执行：

```bash
sudo cp deploy/odai-backup.service /etc/systemd/system/odai-backup.service
sudo cp deploy/odai-backup.timer /etc/systemd/system/odai-backup.timer
sudo systemctl daemon-reload
sudo systemctl enable --now odai-backup.timer
```

定时器每天 03:30 触发（`Persistent=true`，停机错过的任务会在开机后补跑）。服务以 root 运行，使用 `Nice=19`、`IOSchedulingClass=idle` 降低 CPU 与磁盘 IO 优先级。检查状态：

```bash
systemctl list-timers odai-backup.timer
systemctl status odai-backup.timer
journalctl -u odai-backup.service
```

## 手动运行

```bash
sudo systemctl start odai-backup.service
journalctl -u odai-backup.service -n 50 --no-pager
```

也可以直接运行脚本并自定义目录或保留策略：

```bash
sudo /usr/bin/python3 /opt/signin-panel/deploy/backup_db.py \
  --data-dir /opt/signin-panel/data \
  --dest /root/odai-backups/auto \
  --keep-days 14 \
  --keep-min 7
```

成功时输出一行摘要，例如 `backup ok: /root/odai-backups/auto/20261227-033000 files=panel.db,community.sqlite bytes=... removed=...`。启用加密或异地副本时会追加 `encrypted=fernet`、`offsite=ok`/`offsite=failed`。

## 备份加密（可选，最小版）

默认不加密，行为与旧版完全一致。设置环境变量 `ODAI_BACKUP_ENCRYPTION_KEY_FILE` 指向密钥文件后，`deploy/backup_db.py` 会对每份数据库副本使用 `cryptography` 的 Fernet（AES-128-CBC + HMAC）整体加密，再按密文计算大小和 sha256 写入 `manifest.json`；manifest 增加 `"encrypted": true, "encryption": "fernet"`，数据标记增加相同字段。密钥内容不会写入代码、日志、manifest、标记或演练报告。

生成密钥文件并收紧权限（推荐使用 Fernet 标准 key；实际生产请放在备份加密密钥的独立安全位置，不要与备份放在同一目录）：

```bash
sudo install -m 0600 /dev/null /root/odai-backup.fernet.key
/opt/signin-panel/.venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" \
  | sudo tee /root/odai-backup.fernet.key >/dev/null
sudo chmod 600 /root/odai-backup.fernet.key
```

也可以写入任意非空口令（脚本在不是合法 Fernet key 时用 SHA-256 派生 Fernet key；推荐直接用 Fernet key）。运行备份时将变量写入服务/定时器环境（systemd 可用 `sudo systemctl edit odai-backup.service` 添加 `[Service]` 下的 `Environment=...`，或直接在命令行临时指定）：

```bash
sudo ODAI_BACKUP_ENCRYPTION_KEY_FILE=/root/odai-backup.fernet.key \
  /usr/bin/python3 /opt/signin-panel/deploy/backup_db.py
```

**密钥文件权限策略：** 脚本要求密钥文件是普通文件（拒绝符号链接），并在权限包含组/其他位（`mode & 077 != 0`）时输出 `warning: encryption key file permissions are too open (...)` 并继续执行。本项选择“警告而非拒绝”，避免密钥文件权限一时配置不当直接中断每日自动备份；部署检查仍应确保密钥文件为 `600`/`400`，`backup_db.py` 与 `restore_drill.py` 均会提示。密钥文件缺失、为空或无法读取时备份直接失败且不会留下半成品；密钥文件权限过宽不会把密钥内容写入日志。

`deploy/restore_drill.py` 使用同一个环境变量 `ODAI_BACKUP_ENCRYPTION_KEY_FILE` 解密：仅在 manifest 标记加密时才读取密钥，先校验密文的 sha256/size，再解密到隔离工作目录，随后执行 SQLite `integrity_check` 与关键表/行数校验。未配置该环境变量时，明文备份的恢复行为与之前完全一致；加密备份缺少密钥会明确失败，错误密钥会输出 `failed to decrypt ... (wrong key or corrupted backup)` 并非零退出，不会把密文当数据库使用。

**轮换与丢失密钥的后果：**

- 备份加密密钥与应用凭据密钥（`ODAI_CREDENTIAL_KEY`）用途不同，应分开保存；备份密钥和备份文件不要放在同一台机器/同一份离线介质上。
- **丢失密钥：** 所有用该密钥加密的备份都无法解密恢复，等同于这些备份全部失效；没有后门或恢复途径。未加密的旧备份仍可按原方式恢复（如有保留）。
- **轮换密钥：** 先保存新密钥，再更新 `ODAI_BACKUP_ENCRYPTION_KEY_FILE` 指向新密钥；轮换后新备份只能用新密钥恢复。旧备份仍需要旧密钥，必须把旧密钥保留到旧加密备份全部超过保留期并清理后再销毁；不要在未确认旧备份可恢复前覆盖/删除旧密钥。需要立即用新密钥替换旧备份时，可使用本地脚本 `deploy/rotate_secrets.py backup --source <旧备份目录> --dest <新备份目录> --old-key-file <旧密钥文件> --new-key-file <新密钥文件> --apply`（先不加 `--apply` 做 dry-run）重加密到新目录并重算 manifest；原备份保持不变，验证 `restore_drill.py` 成功且全部旧备份迁移/过期后才能删除旧密钥。也可先用旧密钥恢复一份明文备份，再按新密钥重新备份并做一次 `restore_drill.py`。完整轮换演练记录见 `docs/SECURITY-REVIEW-ROUND3.md`。
- 恢复演练也应使用与生产相同权限的密钥文件，并在演练报告中只记录加密布尔值和耗时，不记录密钥或密文内容。

## 异地副本（可选，最小版）

设置环境变量 `ODAI_BACKUP_OFFSITE_DIR`（另支持别名 `ODAI_BACKUP_OFFSITE_TARGET`）指向第二目录即可。脚本不引入任何云厂商 SDK、不写死地址或凭据，第二目录可以是独立挂载盘、另一块本地盘或由运维挂载的目录（systemd 定时任务同样通过 `systemctl edit odai-backup.service` 的 `Environment=` 注入）：

```bash
sudo ODAI_BACKUP_OFFSITE_DIR=/mnt/odai-backups-offsite \
  /usr/bin/python3 /opt/signin-panel/deploy/backup_db.py
```

流程与状态：

1. 先完成主备份并写入主目录 `manifest.json`；主备份成功后才尝试异地副本。
2. 将本次备份目录（数据库密文/明文和 `manifest.json`）复制到 `<ODAI_BACKUP_OFFSITE_DIR>/<YYYYMMDD-HHMMSS>/`，目录权限 `700`、文件权限 `600`；复制到临时目录后再原子改名。
3. 复制后逐个文件重新计算 sha256 和大小并与主 `manifest.json` 对比，同时校验 `manifest.json` 本身的 sha256；任何不一致或 IO 失败都会删除本次异地临时目录。
4. **异地失败不影响主备份**：主备份保留且脚本通常仍以 0 退出，只在 stderr 输出 `warning: offsite copy failed: ...`。失败时主备份标记里的 `offsite.ok=false`、记录 `last_error` 和 `last_attempt_at`，并保留此前成功的 `last_success_at`；成功后更新 `offsite.ok=true` 与 `last_success_at`。异地目标与主备份目录或数据目录重叠时按失败记录，不执行复制。
5. 未配置异地目录时不写 `offsite` 字段，行为与旧版一致。`/healthz` 不新增字段（避免扩大服务端改动面）：运维直接读取数据目录中的 `.last-backup.json`（或 `ODAI_BACKUP_MARKER` 指向的文件）查看 `offsite.last_success_at`、`offsite.ok`、`offsite.last_attempt_at`、`offsite.last_error`；`checks.backup` 仍反映最近一次主备份的新鲜度。建议另设定时检查/告警，若 `offsite.configured=true` 且 `last_success_at` 超过约定时限（例如 36 小时）则告警。
6. 异地目录保留策略由部署方自行管理（或定期清理）；本脚本只负责写入和校验，不会删除异地目录中任何非本次临时目录的文件。

## 整机恢复（新机器重建）

目标：在全新机器上用**代码 + 离线 wheelhouse + 最新可用备份 + 独立密钥/配置**重建服务，并在切流前完成验证。不要直接使用生产备份文件做本地演练；本地演练请用 `deploy/rebuild_drill.py` 和本地假数据。

### 步骤清单

1. **新机准备与装依赖**：安装 Python 3.11+、`python3-venv`、基础构建/证书工具；创建运行用户与目录（如 `/opt/signin-panel`、`/opt/signin-panel/data`、`/opt/signin-panel-releases`）。防火墙只开放反向代理所需端口；先不要启动对外服务。
2. **准备离线 wheelhouse**：在受控构建机下载 `requirements.lock` 对应 wheel（`python3 -m pip download --only-binary=:all: --dest <wheelhouse> -r requirements.lock`），生成并核对 `SHA256SUMS`，复制到新机。不要在线覆盖服务器共享 venv；如使用 `requirements.lock` 作为固定版本，安装时加 `--no-index --find-links <wheelhouse>`。
3. **拉代码/发行包**：按发布流程拉取目标提交或发行归档到 `/opt/signin-panel-releases/<提交号>`（至少包含 `app/`、`static/`、`deploy/`、`requirements.txt`、`requirements.lock`），核对提交号/归档校验和。只读代码，不把任何生产密钥或 `.env` 放进代码目录。
4. **创建新 venv 并验证依赖**：
   ```bash
   python3 -m venv /opt/signin-panel/.venv-rebuild-YYYYMMDD
   VENV=/opt/signin-panel/.venv-rebuild-YYYYMMDD
   "$VENV/bin/python" -m pip install --no-index --find-links <wheelhouse> \
     --only-binary=:all: -r requirements.lock
   "$VENV/bin/python" deploy/check_lock.py \
     --lock requirements.lock --requirements requirements.txt
   "$VENV/bin/python" -c "import app.main"
   ```
   也可在恢复/演练阶段复用已有解释器做本地验证（见 `rebuild_drill.py`），但生产新机应以 wheelhouse 安装出的独立 venv 为准。
5. **获取并核对备份**：把最新加密/明文备份与对应密钥文件带到新机（密钥权限 `600`，独立于备份介质）。先用隔离恢复演练校验备份（不改生产数据目录）：
   ```bash
   sudo ODAI_BACKUP_ENCRYPTION_KEY_FILE=/path/backup.fernet.key \
     "$VENV/bin/python" /opt/signin-panel-releases/active/deploy/restore_drill.py \
     --backup-dir /path/to/backup \
     --work-dir /var/tmp/odai-restore-drill \
     --data-dir /opt/signin-panel/data
   ```
   确认 `summary: status=ok`、manifest sha256/size、`PRAGMA integrity_check=ok` 与关键表/行数。若是加密备份，使用 `ODAI_BACKUP_ENCRYPTION_KEY_FILE`；恢复出的工作目录是明文，验证后按安全流程处理，不要留在临时目录。
6. **恢复数据到新 data 目录**：确认旧服务/旧进程全部停止且没有进程写数据目录后，将上一步恢复出的 `panel.db`（以及存在的 `community.sqlite`）以 `0600` 安装到 `/opt/signin-panel/data/`，清理旧 `-wal`/`-shm`，并确认属主为运行用户；保留旧数据快照（如有）用于回滚。可参考上文“手工恢复步骤”，加密备份必须先在步骤 5 用 `restore_drill.py` 解密校验，再安装明文数据库。
7. **配置 env 与密钥**：按 `.env.example` 和 `deploy/signin-panel.conf` 创建环境配置/服务单元，至少设置 `SIGNIN_PANEL_DATA_DIR`、`ODAI_HOST`/`ODAI_PORT`、会话与管理配置；设置应用密钥 `ODAI_CREDENTIAL_KEY`（与备份加密密钥分开保管，权限 `600`，不写入日志或仓库）；如需自动备份，设置 `ODAI_BACKUP_ENCRYPTION_KEY_FILE`、`ODAI_BACKUP_OFFSITE_DIR`、`ODAI_BACKUP_MARKER`（如使用自定义路径）。确认备份密钥文件权限 `600`/`400`，并确认新机时间同步正常（备份新鲜度与 JWT/会话有时效判断）。
8. **启动服务**：按发布方式启动（systemd 单服务或 `deploy/rolling.py` 滚动父进程）。首次启动时确认日志无数据库/迁移错误、数据目录、静态资源与密钥加载正常；不要在恢复未验证前开启自动写入/定时任务高峰。
9. **验证**：访问 `/healthz`（期望 HTTP 200，`checks.db/schema/scheduler` 为真；`checks.backup` 反映主备份标记；若使用备份加密/异地副本，直接检查 `.last-backup.json` 的 `encrypted`/`offsite.last_success_at`）；打开首页（`/` 返回构建后的静态页面）；检查 `/api/auth/me` 与真实管理员登录/关键业务数据读取；运行一次手动备份并确认 `manifest.json`、`/healthz` 与异地副本（如启用）更新；在隔离目录再运行一次 `restore_drill.py` 与 `rebuild_drill.py`（使用本地假数据/备份模板时）确认恢复链路可用。不要用真实生产账号做高风险写操作。
10. **切流量**：确认验证通过后，再将反向代理/DNS/负载均衡流量切到新机；观察日志、错误率与备份定时器（`systemctl list-timers odai-backup.timer`）。保留旧机/旧数据快照一个观察窗口，按回滚方案可随时切回。

### 本地整机重建演练脚本 `deploy/rebuild_drill.py`

`deploy/rebuild_drill.py` 在**新临时目录**中模拟整机重建，只读取指定备份（请使用本地生成的假数据备份，禁止指向生产备份做本地演练）：

```bash
sudo /usr/bin/python3 /opt/signin-panel/deploy/rebuild_drill.py \
  --backup-dir /path/to/local-fake-backup \
  --target-dir /tmp/odai-rebuild-drill \
  --data-dir /opt/signin-panel/data \
  --report /tmp/odai-rebuild-drill-report.json
```

- **安全拒绝**：目标目录落在现有数据目录内/与数据目录重叠、与备份目录重叠、是符号链接/文件系统根目录时直接拒绝；目标目录非空时默认拒绝覆盖，只有显式 `--force` 才清空目标（即使 `--force` 仍拒绝数据目录和重叠目录）。默认未给 `--target-dir` 时使用系统临时目录并在结束后清理（`--keep` 保留）；显式 `--target-dir` 演练后保留供检查。
- **代码副本与解释器**：复制源树的 `app/`、`static/`、`requirements.txt`、`requirements.lock`、`.env.example` 到 `<target>/code`；默认**复用当前解释器**（报告 `interpreter.mode=reused`），因为本地演练不应联网安装依赖或改动共享 venv，且当前解释器已安装运行依赖。生产整机恢复仍按上文用离线 wheelhouse 建独立 venv。
- **数据恢复**：使用 `restore_drill` 同一套 manifest/sha256/解密/integrity/关键表校验逻辑，把 `panel.db`、`community.sqlite` 恢复到 `<target>/data`（`0600`），不触碰原数据目录或备份目录。
- **最小 env 配置**：生成 `<target>/drill.env`（`0600`），明确标注 `SYNTHETIC FAKE VALUES, NOT PRODUCTION CONFIG OR SECRETS`；其中使用临时随机生成的假 `ODAI_CREDENTIAL_KEY`、假管理员口令和占位配置，不写入生产密钥，密钥值不进入日志或报告。
- **本地启动方式**：用**当前解释器启动 `uvicorn app.main:app` 到 `127.0.0.1` 的随机空闲端口**（而不是进程内 TestClient）。原因：uvicorn 会走真实 FastAPI lifespan、路由、静态挂载和后台线程启动路径，更接近整机重建后的真实进程；随机回环端口避免占用生产端口或端口冲突。服务在验证结束后自动停止，日志保留在 `<target>/logs/uvicorn.log`。
- **验证项**：`/healthz` 返回 HTTP 200 且 `status=ok`、db/schema/scheduler 正常；首页 `/` 返回包含 HTML 的页面；`/api/auth/me` 返回认证配置结构；未携带会话访问受保护 auth 接口与错误凭据登录返回 401。
- **报告**：默认输出文本步骤和汇总；`--report <file>` 写 JSON 报告，`--format json`（或 `--json`）向 stdout 输出可解析 JSON。报告包含 `status`、`backup_timestamp`、`files`、`encrypted`、`checks.{healthz,home,auth}` 以及耗时字段 `timings.restore_sec`（恢复）、`timings.startup_sec`（启动）、`timings.verify_sec`（验证）、`timings.total_sec`（总耗时，另含 `prepare_sec`/`code_copy_sec`/`env_sec`）。耗时只是本机演练观测值，不能替代生产 RTO 实测。

### RTO 实测记录模板

每次整机恢复或灾备演练后填写并归档（不要记录任何密钥、口令或真实用户数据）：

| 字段 | 记录 |
| --- | --- |
| 演练日期/执行人/审批人 | |
| 恢复类型（本地 rebuild_drill / 新机整机恢复） | |
| 代码提交号与发行包 sha256 | |
| 备份时间戳、大小、是否加密、来源（主/异地） | |
| Python/venv/wheelhouse 版本与校验 | |
| 开始时间（恢复指令发起） | |
| 阶段耗时：准备代码+依赖 / 恢复数据 / 配置 env / 启动 / 验证 / 总耗时（秒） | |
| 数据校验结果（manifest/integrity/关键表行数） | |
| `/healthz`、首页、`/api/auth/me`、真实登录/关键读取结果 | |
| 备份与异地副本状态（`.last-backup.json` 的 `offsite.last_success_at`） | |
| 切流完成时间与业务可用确认 | |
| RTO 实测（总耗时）与目标差距/问题项 | |
| 回滚演练结果与遗留风险 | |

本地演练可直接引用 `rebuild_drill.py` JSON 报告的 `timings` 数值；生产整机恢复按实际时间点手工记录各阶段。

## 回滚

1. **恢复前保留现场**：整机恢复或数据替换前先停止所有写入进程，把原 `data` 目录（至少 `panel.db`、`community.sqlite` 及对应 `-wal`/`-shm`）完整移动到备份位置，不覆盖原件；保留失败的新数据目录供排查。
2. **代码/依赖回滚**：优先使用已保留的旧 release 目录与旧版本 venv/离线 wheelhouse，按 `deploy/README.md` 的 `release.sh publish <旧提交号>` 或 systemd 重启切回；不要在线覆盖共享 venv。若旧 venv 已删除，按旧 `requirements.lock` 从旧 wheelhouse 重建独立 venv 并执行 `check_lock.py` 后再切回。
3. **数据回滚**：停止新服务并确认无残留 worker → 移走当前数据库（保留现场）→ 将恢复前保存的旧数据库文件以 `0600` 放回数据目录并清理不匹配的 `-wal`/`-shm` → 启动服务 → 按“验证”步骤复核；如旧库有未应用的迁移，使用匹配旧版本的代码/venv 启动。
4. **加密与密钥回滚**：仅更新配置指向旧密钥文件不会自动让旧备份可恢复；恢复旧加密备份时必须在 `restore_drill.py`/恢复流程中设置对应的旧 `ODAI_BACKUP_ENCRYPTION_KEY_FILE`（或先恢复明文再按新密钥备份）。密钥丢失无法回滚，只能依赖未加密旧备份或离线副本；因此密钥轮换前必须验证旧密钥仍在且旧备份保留策略明确。
5. **异地副本回滚**：主备份不可用时，从 `ODAI_BACKUP_OFFSITE_DIR/<时间戳>/` 取副本，按相同 manifest 校验和密钥规则执行 `restore_drill.py` 验证后再恢复；不要在未校验 sha256/完整性前直接覆盖数据目录。
6. **切流回滚**：切流后若发现异常，立即将反向代理/DNS/负载均衡切回旧机或旧实例；确认旧机数据未被新机写入破坏后，再决定是否用新机数据反向同步（一般应停止写入并按数据库恢复流程处理）。保留日志、演练报告与数据库快照用于复盘，但不要保留含密钥的临时 env 文件。

## 恢复演练

### 隔离恢复演练（不修改生产）

服务以 `odai` 用户运行、无法读取 `/root`，演练脚本需以 root 执行。`deploy/restore_drill.py` 默认仅使用标准库（仅在 manifest 标记加密备份时按需导入 `cryptography` 并使用 `ODAI_BACKUP_ENCRYPTION_KEY_FILE` 解密）：将备份复制到隔离目录，依次校验 `manifest.json` 的 sha256/size、解密（如加密）、`PRAGMA integrity_check`、只读打开与关键表/行数（panel：`users`/`accounts`/`sessions`/`settings`；community：`kv`，缺表会报告），输出每步耗时与汇总，任一步失败均非零退出。若 `--work-dir` 落在数据目录内或与备份目录相同/重叠会直接拒绝退出，不会覆盖生产数据。

默认从 `/root/odai-backups/auto` 自动选择最新合法 `YYYYMMDD-HHMMSS` 目录，工作目录使用临时目录并在结束后清理：

```bash
sudo /usr/bin/python3 /opt/signin-panel/deploy/restore_drill.py
```

也可以指定某份备份并保留隔离工作目录用于检查（`--data-dir` 可覆盖生产数据目录，默认 `$SIGNIN_PANEL_DATA_DIR` 或 `/opt/signin-panel/data`）：

```bash
sudo /usr/bin/python3 /opt/signin-panel/deploy/restore_drill.py \
  --backup-dir /root/odai-backups/auto/20261227-033000 \
  --work-dir /var/tmp/odai-restore-drill
```

### 手工恢复步骤

1. 选择备份目录，核对 `manifest.json` 中的大小与 sha256，并校验副本完整性（隔离演练脚本已自动执行这些检查）：

   ```bash
   cd /root/odai-backups/auto/20261227-033000
   sha256sum panel.db community.sqlite
   /usr/bin/python3 - <<'PY'
   import sqlite3
   for name in ("panel.db", "community.sqlite"):
       try:
           conn = sqlite3.connect("file:%s?mode=ro" % name, uri=True)
       except sqlite3.OperationalError:
           continue
       print(name, conn.execute("PRAGMA integrity_check").fetchone()[0])
       conn.close()
   PY
   ```

   每个存在的文件都应输出 `ok`，sha256 应与 `manifest.json` 一致。

2. 停止写入。直接恢复时执行 `sudo systemctl stop signin-panel.service` 并确认没有残留工作进程仍在写数据目录。使用滚动发布时，先按 [README.md](README.md) 停止或回滚旧/新工作进程，进入维护窗口，确保所有进程都已退出后再替换文件。

3. 先移走当前数据库文件保留现场，再恢复备份，并清理旧的 `-wal`/`-shm` 文件，避免 SQLite 重放不匹配的日志：

   ```bash
   sudo mkdir -p /root/odai-restore-old
   sudo mv /opt/signin-panel/data/panel.db /root/odai-restore-old/ 2>/dev/null || true
   sudo mv /opt/signin-panel/data/community.sqlite /root/odai-restore-old/ 2>/dev/null || true
   sudo rm -f /opt/signin-panel/data/panel.db-wal \
     /opt/signin-panel/data/panel.db-shm \
     /opt/signin-panel/data/community.sqlite-wal \
     /opt/signin-panel/data/community.sqlite-shm
   sudo install -m 0600 -o root -g root panel.db /opt/signin-panel/data/panel.db
   # 备份中存在 community.sqlite 时才恢复它
   sudo install -m 0600 -o root -g root community.sqlite /opt/signin-panel/data/community.sqlite
   ```

   如实际服务数据属主不是 `root:root`，将 `-o`/`-g` 调整为对应运行用户与组；恢复后的文件权限必须为 `600`。

4. 启动服务并验证：

   ```bash
   sudo systemctl start signin-panel.service
   systemctl status signin-panel.service
   journalctl -u signin-panel.service -n 100 --no-pager
   ```

   检查首页、登录及关键数据读取正常，日志中无数据库错误。滚动发布场景确认恢复完成后，再按正常发布流程启动或切换版本。

## 保留策略

- 只处理 `--dest` 下名称严格符合 `YYYYMMDD-HHMMSS` 且为合法时间的目录；其他目录、文件、符号链接一律不删除。
- 始终保留最近 `--keep-min` 份（默认 7 份），即使它们已超过 `--keep-days`。
- 其余备份仅在时间早于 `--keep-days`（默认 14 天）时删除，即同时满足“超过保留天数”和“超出最近保留份数”才会清理。
- 清理失败的目录会输出 warning，脚本以非零状态退出，但本次新备份仍然有效。
- 备份目录权限为 `700`，数据库副本与 `manifest.json` 权限为 `600`。
