# 网关滚动发布

仅适用于 Linux、单机共享数据目录、兼容当前 Uvicorn 的版本。父进程保留端口，候选进程先在回环地址执行应用启动和首页检查。通过后启动公网监听，再通知旧进程停止接收并排空请求。交接瞬间两个版本可能同时接收。健康检查失败保留原进程，不回滚数据库。

## 首次启用

1. 在构建机运行前端构建并提交 static/app 与对应源码。检查目标提交、数据备份、内存及依赖。发布脚本只导出已提交的文件，不构建前端。
2. 在 /opt/signin-panel 执行 bash deploy/release.sh init <提交号>。只初始化一次。核对现有服务的用户、环境变量、数据目录和虚拟环境。
3. 在维护窗口把 signin-panel.conf 安装为 /etc/systemd/system/signin-panel.service.d/rolling.conf，执行 systemctl daemon-reload。现有单进程无法交出监听端口，待流量排空后首次重启 signin-panel.service，再核对首页、接口、日志和定时任务。

## 后续发布

运行 bash deploy/release.sh publish <提交号>。回滚使用相同命令指定旧提交。不要使用 restart。检查 /opt/signin-panel-releases/active 和 journalctl -u signin-panel。上次排空未结束时发布会被拒绝，确认后再试。保留活动、排空及回滚版本，按磁盘余量清理其他目录。旧版资源会复制到新目录以支持已打开的页面。

虚拟环境共享，禁止在线覆盖依赖。依赖、父进程逻辑、服务配置变更需要单独维护。数据库迁移必须前后兼容。进程内会话、限流、实时推送不共享，WebSocket 需要重连。排空不设强制超时，卡住时检查长请求。定时任务及对账通过共享目录文件锁交接。

隔离测试用 .venv/bin/python deploy/check_rolling.py，使用临时目录和本机随机端口。
