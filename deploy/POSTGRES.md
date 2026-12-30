# ODAI 的 PostgreSQL 部署

现有 SQLite 安装只在数据目录没有 `postgres.required` 和 `postgres.dsn` 时继续使用 SQLite。PostgreSQL 需要 16 或以上版本。默认每个进程的连接池上限为 16，可用 `ODAI_PG_POOL_SIZE` 调整。滚动发布时应为两个工作进程和运维任务预留连接。

## 迁移

1. 安装当前锁文件的依赖，先在 SQLite 上完成本版升级。将受限数据库角色的 libpq 连接串保存在仓库外，权限 0600。目标数据库应为空，使用 UTF-8，建议 C 排序，高权限管理账号仅用于运维。
2. 用独立试验库执行下面的命令。主库与同目录的 `community.sqlite` 均以只读方式打开。导入在一个事务内完成，逐表比对全量行摘要并检查外键、序列、触发器与日志索引。若社区库位于其他目录，传入 `--community`。

```sh
.venv/bin/python deploy/migrate_postgres.py --source /path/to/panel.db --dsn-file /secure/trial-dsn
.venv/bin/python -m deploy.test_postgres /secure/trial-dsn test_billing_consistency test_gateway_regressions test_hosting_filters
```

3. 测试库名须以 `_test` 或 `_trial` 结尾。测试使用临时 schema。正式切换前暂停入口，等请求结算后停止所有写入进程，保存 SQLite 文件及其 WAL、密钥和运行环境。以正式库的连接文件再执行一次导入，校验账务。
4. 以应用用户可读、权限 0600 的方式将正式连接文件装到数据目录的 `postgres.dsn`，创建 `postgres.required`，将原 SQLite 文件移至离线回退目录。启动应用，检查 `/healthz`、`deploy/reconcile_billing.py`、日志和数据库连接，再开放流量。数据目录由 `SIGNIN_PANEL_DATA_DIR` 指定。应用启动依赖 PostgreSQL 可用，连接失败会停止启动。

## 备份和恢复

生产部署通过无公网端口的 PostgreSQL 18 容器与 Unix 套接字连接。备份脚本在容器内通过 `/run/pg-odai` 和只读管理密码文件 `/run/odai-password` 导出 public schema。默认容器和数据库分别为 `odai-pg`、`odai_live`。其他部署须相应设置 `ODAI_PG_CONTAINER`、`ODAI_PG_DATABASE`，并确保套接字及密码文件路径一致。更换实例时同步更新备份配置。

```sh
python3 deploy/backup_db.py --data-dir /path/to/data --dest /secure/backups
python3 deploy/restore_drill.py --backup-dir /secure/backups
```

恢复演练在独立断网容器中校验、还原并核对关键表，使用本地的 `postgres:18-alpine` 镜像和 1 GiB 临时文件系统。备份沿用原有加密和轮换配置。凭据解密所需密钥与数据库连接配置须另行保管。正式恢复请将解密后的 `panel.dump` 用匹配版本的 `pg_restore --exit-on-error --clean --if-exists --no-owner --no-acl` 还原到**新建的空库**并重新核账。数据库所有者应为应用角色。

## 回退与后续升级

开放业务写入前如验证失败，可停服、保留目标库、撤下两个 PostgreSQL 标记文件并还原冻结时的 SQLite 文件。产生新写入后只回滚到兼容 PostgreSQL 的代码，数据从 PostgreSQL 备份恢复并核对增量。禁止直接启用旧 SQLite，以免丢失新交易。后续改表时必须同步维护 PostgreSQL 迁移和版本校验，SQLite 的启动建表脚本不会在 PostgreSQL 上运行。
