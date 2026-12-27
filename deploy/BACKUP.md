# 数据库自动备份

`deploy/backup_db.py` 使用 Python 标准库和 SQLite 在线备份 API（`Connection.backup`）备份 `panel.db` 与存在时的 `community.sqlite`，无需停止服务。备份默认写入 `/root/odai-backups/auto/<YYYYMMDD-HHMMSS>/`，每个目录包含数据库副本与 `manifest.json`（备份时间、文件名、大小、sha256）。备份完成后对副本执行 `PRAGMA integrity_check`，失败会删除该份备份目录并非零退出，不会留下半成品。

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

成功时输出一行摘要，例如 `backup ok: /root/odai-backups/auto/20261227-033000 files=panel.db,community.sqlite bytes=... removed=...`。

## 恢复演练

1. 选择备份目录，核对 `manifest.json` 中的大小与 sha256，并校验副本完整性：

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
