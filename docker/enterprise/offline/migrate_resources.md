# 迁移 Worker 本地资源

适用于已升级数据库结构、已配置 Worker 拓扑的 PostgreSQL 站点。先停止业务写入，按 [全站备份说明](site_backup.md) 备份数据库、对象和节点卷，验证备份后再开始。迁移期间只启动数据库和专用的临时容器。保持各节点原有数据卷、节点 ID、数据库和对象存储配置。所有命令均使用升级后的 moss-server Python 环境。

## 逐机扫描

将离线包中的 `compose/migrate_resources.py` 只读挂到临时容器的 `/migrate_resources.py`，并将本机专用工作目录挂到 `/review`。用 Worker 服务的环境运行，不要启动普通服务进程。每个 Worker 在本机执行一次。

```sh
python /migrate_resources.py scan > "/review/${MOSSWORK_NODE_ID}.json"
```

脚本按业务库记录查找技能包、已发布专家目录和知识库原件，生成文件摘要、大小和分块清单，不写入共享资源。清单可能包含业务文件名，只交给授权运维人员。

## 汇总与复核

把各节点的扫描结果集中到同一审阅目录。以两台 Worker 为例，在同版 Python 环境执行以下命令。

```sh
python /migrate_resources.py plan /review/worker-a.json /review/worker-b.json > /review/plan.json
```

必须覆盖拓扑中的所有 Worker，每台一次。检查计划里的 `unique_chunk_bytes` 和每项来源。容量为本次候选分块去重后的总量，未扣除共享存储里已有的分块，另需预留数据库索引和缓存空间。

| 状态 | 处理 |
| --- | --- |
| `ready` | 副本一致，指定一个来源节点导入。核对目录、文件及摘要。 |
| `conflict`、`missing` | 整项跳过。管理员核实完整权威副本并保留差异副本，补齐原件后重新扫描。禁止拼接目录或用空索引补齐。 |
| `catalog_changed` | 各节点的目录记录不同，确认停写及站点配置后重扫。 |
| `shared`、`withdrawn` | 已有共享记录或已经撤回，禁止旧副本覆盖。核对 `differs` 中的节点。 |

## 应用与验证

复核后，将同一计划只读挂载至各临时容器，单独记录通过复核的顶层 `sha256` 字段。依次在每台 Worker 的临时容器运行。

```sh
python /migrate_resources.py apply /review/plan.json --approve "$APPROVED_SHA256"
```

只处理本机负责的 `ready` 项。校验失败时保留已导入项，查明变更后重新扫描并复核。无变更时可重复运行同一计划。成功导入的知识库原件进入待索引状态。先复扫确认共享记录，再启动 Worker 等待索引就绪，在另一台节点验证下载、检索、专家安装和技能挂载。原文件与旧索引均保留。回退时先停止写入，按全站备份说明恢复同一批次的数据库、对象和卷。
