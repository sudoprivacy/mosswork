# 工作区恢复证明

独立验证主机运行交付包中的 `verify_workspace_restore.py`。它读取备份机构签名的一致快照目录记录，比较快照和目标暂存数据，使用恢复机构的 Ed25519 私钥签发 `restored-snapshot-v1`。Control 的 `apply-certificate` 接受该格式，并在切换时重新检查冻结记录、原节点停止证明和目标租约。

## 准备数据和身份

1. 在维护端导出 `mosswork execution freeze-workspace AGENT --target TARGET_NODE --source-boot SOURCE_GENERATION` 的完整 JSON。将它保存为 `challenge.json`。用 `mosswork execution nodes` 导出 `nodes.json`。两个文件都通过受信的 Control 管理通道传给验证主机。
2. 备份机构从同一应用一致性点取得三棵树，分别放在快照根目录的 `volume/`、`memory/`、`checkpoint/` 下。`volume/` 对应完整 Docker 卷根。后两棵树保存该实例的记忆和执行检查点。SQLite 应包含一致备份的数据库和恢复所需的日志。外部数据库可采用能稳定重现的实例级逻辑导出，目标侧应从已恢复的数据库以相同方式导出。备份机构核实快照边界、数据范围和检查点位置后签名。单纯复制在线数据库文件无法确立这个一致性点。
3. 在目标机器按原名恢复暂存卷，保留真实的 `mosswork.agent.id` 标签、文件 UID/GID 和权限。目标侧准备对应实例的记忆与检查点目录。数据来自待启用的实际恢复对象。快照保持不可变。从比较开始直到 Control 完成切换，维护方须隔离暂存数据的写入者并保持目标绑定。扫描器的只读挂载只约束扫描进程。
4. 独立验证主机准备 Python 3.11+、`cryptography` 和 Docker CLI。为快照读取端和目标端配置可信 Docker context，远端使用身份已核对的 SSH 或双向 TLS。两个 Docker 守护进程须预装同一审核过的 Linux Python 3.11+ 镜像。脚本按镜像 ID 运行只读、无网络的短时读取容器。快照路径属于快照 context 对应的 Docker 主机，暂存路径属于目标 Docker 主机。恢复私钥只保存在验证主机。

## 独立主机策略

下列 `policy.json` 中的值由恢复机构根据资产台账、备份公钥和已核验的节点登记填写。`instances` 以 challenge 中的数字 `instance_id` 为键，路径指向该实例的两个实际暂存目录。`machines` 与 Control 的 `MOSSWORK_RECOVERY_TRUST_FILE` 使用相同的机器标识。

```json
{
  "cluster": "CLUSTER_ID",
  "machines": {"worker-b": "MACHINE_B", "worker-c": "MACHINE_C"},
  "snapshot_public_key": "BASE64_RAW_ED25519_BACKUP_PUBLIC_KEY",
  "snapshot_context": "trusted-backup",
  "reader_image": "sha256:REPLACE_WITH_64_HEX_DIGITS",
  "targets": {
    "worker-c": {
      "context": "trusted-worker-c",
      "daemon_id": "PINNED_DOCKER_DAEMON_ID",
      "instances": {"42": {"memory": "/srv/restore/42/memory", "checkpoint": "/srv/restore/42/checkpoint"}}
    }
  }
}
```

镜像 ID 用 `docker --context CONTEXT image inspect --format '{{.Id}}' IMAGE` 核对。守护进程 ID 用 `docker --context CONTEXT info --format '{{.ID}}'` 核对。验证机构独立维护策略，尤其是物理机与 context 的对应关系。配置中的公钥为 32 字节 Ed25519 原始公钥的标准 Base64。

## 快照目录记录

在可信快照挂载仍可用时，备份机构运行下列命令，标准输出为三棵树的合并 SHA-256。

```sh
python3 verify_workspace_restore.py manifest \
  --policy /etc/mosswork-recovery/policy.json --snapshot /snapshots/ACTUAL_SNAPSHOT
```

备份机构将摘要和下列来源字段写入 `payload`，对 UTF-8 编码的规范 JSON 签名。规范编码为 Python `json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()`。保存 `{"payload": payload, "signature": BASE64_SIGNATURE}` 为 `snapshot-record.json`。同一文件和公钥也用于后续独立复核。

| 记录字段 | 取值来源 |
| --- | --- |
| `kind`、`consistency` | 分别为 `consistent-workspace-snapshot-v1`、`volume-memory-and-checkpoint` |
| `cluster`、`agent_id`、`instance_id`、`user_id` | 快照采集时的集群、专家和属主身份，数字字段保存为 JSON 整数 |
| `source_node`、`source_machine`、`source_boot`、`source_version` | 原 Worker、其物理机标识、完整执行代次和放置版本 |
| `volume_name` | 备份时核实的 Docker 卷名，形如 `mosswork_workspace_` 加 24 位小写十六进制 |
| `snapshot_id`、`checkpoint_id`、`snapshot_at` | 备份系统可追溯的快照、检查点标识及快照 UTC Unix 秒 |
| `manifest_sha256` | `manifest` 命令对该不可变快照重新计算的摘要 |

## 签发与验收

```sh
umask 077
python3 verify_workspace_restore.py issue \
  --policy /etc/mosswork-recovery/policy.json \
  --snapshot /snapshots/ACTUAL_SNAPSHOT --record snapshot-record.json \
  --challenge challenge.json --nodes nodes.json \
  --key /run/secrets/recovery-signing.pem --output /evidence/RECOVERY_ID
```

`--key` 接受 Ed25519 PKCS#8 PEM 私钥。Control 的信任文件在 `keys.restored-snapshot-v1` 配置对应的原始公钥 Base64。输出目录使用新路径。保留 `evidence.json`、原始快照目录记录及 challenge，向 Control 提交 `certificate.json`。

签发方在比较前后均核对目标守护进程、Worker 容器 ID、运行状态、启动标签、Docker 启动时间与 Control 的完整代次，并读取实际卷的名称、驱动和标签。卷须为无自定义选项的本地命名卷，验证期间没有运行中的容器使用它。节点租约须有效，长时间扫描时应从 Control 原子刷新 `nodes.json`。

每棵树均包含根目录、空目录和相对路径。每个条目比较类型、数字 UID/GID、权限位和读取器可见的扩展属性。常规文件比较长度和内容 SHA-256，符号链接逐字比较链接目标，硬链接核对同一组件内的关系。缺项、多项、FIFO、套接字、设备文件、跨组件硬链接或嵌套挂载都会中止签发。对尚无数据的组件，备份机构签名的清单应保留空目录。验证器按块读取文件内容，内存占用随路径及其元数据数量增长。

v1 证明的两个摘要分别绑定源和目标的清单、challenge、快照来源记录、机器、Docker 卷观测与暂存路径。它们应相同，且等于 `sha256sum evidence.json` 的结果。Control 将签发时间限制在冻结之后的有效窗口，已受理的同一份证明可重复提交。

旧主机失联时，由外部基础设施平台核实隔离状态、产生真实事件编号并使用独立密钥签发 `external-isolation-v1`。维护端先提交实际隔离证明，再提交恢复证明。保留原 `unknown` 运行供业务核对。

```sh
mosswork execution apply-certificate /evidence/platform-isolation.json
mosswork execution apply-certificate /evidence/RECOVERY_ID/certificate.json
```

## 从已保存的审批继续运行

Control 接受工作区恢复证明后，员工可以对自己的原运行调用 `POST /api/executions/{run_id}/resume-checkpoint`。从运行事件中的 `execution.checkpoint` 读取 `seal.approval_id`、`seal.operation_id` 和 `seal.allowed`，核对原审批展示的动作与参数。请求示例使用人工代答。

```json
{"request_id":"decision-71","approval_id":"<原审批 ID>","decisions":[{"type":"respond","message":"使用周报"}]}
```

`202` 表示 Control 已登记决定。网络重试使用相同的 `request_id` 和请求内容。如果旧 Worker 已收到审批但尚未消费，沿用原审批请求号和内容。在原 `run_id` 下读取运行事件和终态。目标 Worker 领取后再次失联，运行进入 `unknown`，由操作人员核对实际结果。

当前适配 Control 提交的员工文本任务，支持原生 LangChain 静态策略的单动作顶层审批。Worker 在原节点记录实际中断、工具调用 ID、检查点内容和最新数据版本。目标 Worker 持有原线程锁，复核当前资源授权、节点代次、检查点及待处理写入，再将决定交回 LangGraph。受理的决定限于该暂停允许的 `approve`、`reject` 或 `respond`。备份集的 `checkpoint_id` 和单个 LangGraph 检查点的 ID 分别校验。

此路径要求旧执行代次有停机记录、目标放置已由恢复证明激活，而且检查点存储由受理 Worker 独占写入。实现核验的第三方版本为 LangGraph 1.2.11 和 LangChain 1.4.2。历史任务缺少原暂停记录、动态审批回调、子图、多动作、外部调用结果待确认，以及需要重新取得真人授权的托管后端任务，均保留给人工核对。
