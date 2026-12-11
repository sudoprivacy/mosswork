# Worker 故障报警

在现有监控中定时查询 A 上的 `mosswork` PostgreSQL 主库，并把报警与恢复通知发给值班组。采集器部署在能独立访问主库的位置，Worker 全部离线时仍可采集。

| 信号 | 何时报警 | 值班操作 |
| --- | --- | --- |
| `unregistered` | 预期节点没有 `role='worker'` 的注册记录 | 核对部署清单、Worker 启动日志、到 Control 的专网连通性。 |
| `offline` | 预期节点已注册，状态为 `suspect`、`stopped` 或数据库时间已到租约截止点 | 核对容器及租约。有效租约内的 `draining` 表示正在排空。计划维护时按节点静默此信号。 |
| `unknown_runs` | 全集群有 `state='unknown'` 的任务，包括已退役节点上的任务 | 从「高级设置 → 执行节点 → 只读核对」检查任务号、模型预留、工具回执和检查点。保留运行证据，人工核对后再决定如何结算。 |

## 创建监控视图

由数据库管理员在 `mosswork` 库的 `psql` 会话中执行。将 `VALUES` 中的两个节点 ID 换成站点**预期在线**的 Worker ID，扩缩容时同步维护。保留独立清单才能发现从未成功注册的节点。视图只输出节点 ID、信号名和数值。

```sql
BEGIN;
CREATE ROLE moss_node_monitor LOGIN;
CREATE SCHEMA moss_monitor;
CREATE VIEW moss_monitor.worker_signals AS
WITH expected(node_id) AS (VALUES ('runtime-worker'::text), ('runtime-worker2')),
     workers AS (
         SELECT e.node_id, n.state, n.lease_until
         FROM expected AS e
         LEFT JOIN public.execution_nodes AS n ON n.node_id = e.node_id AND n.role = 'worker'
     )
SELECT node_id, 'unregistered'::text AS signal, (state IS NULL)::int AS value FROM workers
UNION ALL
SELECT node_id, 'offline', CASE WHEN state IN ('suspect', 'stopped')
    OR lease_until <= extract(epoch FROM statement_timestamp()) THEN 1 ELSE 0 END FROM workers
UNION ALL
SELECT 'cluster', 'unknown_runs', count(*) FROM public.execution_runs WHERE state = 'unknown';
GRANT CONNECT ON DATABASE mosswork TO moss_node_monitor;
GRANT USAGE ON SCHEMA moss_monitor TO moss_node_monitor;
GRANT SELECT ON moss_monitor.worker_signals TO moss_node_monitor;
COMMIT;
```

在同一交互会话输入 `\password moss_node_monitor`，按提示设置独立密码。把密码保存到监控平台的机密存储或采集账号的 `.pgpass`（Unix 权限 `0600`）。账号只需这个视图的读取权限。部署包、命令行、日志和通知中只保留连接名称与报警标签。远端采集复用受控加密专网或已配置的 PostgreSQL TLS 连接，并限制数据库入口来源。

## 接入现有报警

支持 SQL 数据源的监控可每 30 秒执行下面的查询。以 `node_id` 和 `signal` 标识报警，`value > 0` 触发，回到 `0` 发恢复通知。可对注册和离线信号连续确认两次，对 `unknown_runs` 首次命中即通知。为查询失败、超时或无数据单设采集故障通知。

```sql
SELECT node_id, signal, value FROM moss_monitor.worker_signals;
```

支持外部命令的监控可直接使用下面的 POSIX shell 检查。先为采集账号配置 libpq 服务 `moss_monitor`，指定主机、端口、数据库 `mosswork` 和用户 `moss_node_monitor`。服务文件使用 `~/.pg_service.conf`，密码由机密存储注入密码文件。以下命令用 `0` 表示正常、`2` 表示节点或任务故障、`3` 表示采集失败，输出可直接用作通知正文。

```sh
result=$(PGCONNECT_TIMEOUT=5 PGOPTIONS='-c statement_timeout=5000' \
  psql -XAtw -d 'service=moss_monitor' -v ON_ERROR_STOP=1 -c "
    SELECT CASE WHEN count(*) = 0 THEN 'NO DATA'
                ELSE coalesce(string_agg(node_id || '/' || signal || '=' || value,
                                         ', ' ORDER BY node_id, signal)
                              FILTER (WHERE value > 0), 'OK') END
    FROM moss_monitor.worker_signals") || { echo 'UNKNOWN: Worker 状态采集失败'; exit 3; }
case "$result" in
  OK) echo 'OK: Worker 状态正常'; exit 0 ;;
  'NO DATA'|'') echo 'UNKNOWN: 缺少监控样本'; exit 3 ;;
  *) printf 'CRITICAL: %s\n' "$result"; exit 2 ;;
esac
```

上线验收可在隔离站点把一个尚未注册的测试节点加入视图清单。确认值班端收到 `unregistered=1`，注册后收到恢复通知。生产启用前，同样测试采集故障通知能抵达值班端。
