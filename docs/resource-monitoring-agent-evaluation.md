# 资源监控与 Agent 自测功能汇报

## 结论摘要

mosswork 当前新增了两项面向运维和发布验收的能力。

| 能力 | 主要用途 | 当前入口 | 权限范围 |
| --- | --- | --- | --- |
| 资源监控 | 查看 Worker 容量、沙箱预留、宿主机与 Docker 沙箱趋势 | 管理 -> 资源监控 | `monitoring_view`，管理员可授予 |
| Agent 自测 | 用固定任务比较 baseline 和 candidate 两个专家版本 | 管理 -> Agent 评测，或 `mosswork agent-eval` | 仅管理员 |

资源监控展示“当前还能接收多少沙箱和任务，以及资源是否正在恶化”。页面本身是只读的，不负责限制创建。当前 Worker 执行层另外存在沙箱槽位、共享内存和任务容量准入，监控页面展示的是这些准入状态。Agent 自测回答“当前 Agent 配置是否在固定业务任务上产生回归”。两者可以组合成发布前检查，但 Agent 自测不是通用压测，也不会替代生产告警和容量验收。

## 1. 资源监控

### 1.1 页面和接口

Dashboard 页面位于 `/admin/resource-monitoring`，每 15 秒刷新一次，可切换 `1h`、`6h`、`24h` 窗口。

后端接口如下。

| 接口 | 作用 |
| --- | --- |
| `GET /api/monitoring/capacity` | 读取共享沙箱内存预算、Worker 状态、槽位预留和新增沙箱估算 |
| `GET /api/monitoring/timeseries?node_id=<id>&window=<window>` | 读取某个 Worker 的资源趋势 |
| `GET /_cluster/resource-metrics` | Prometheus 抓取运行时指标，需要独立 Bearer token 文件 |
| `/monitoring/*` | 可选的 Prometheus UI 代理，使用 Mosswork 监控会话 Cookie |

`capacity` 和 `timeseries` 均要求 `monitoring_view`，返回 `Cache-Control: no-store`。监控权限只能由管理员在用户管理中授予或撤销。

实现入口是 `src/octop/api/routers/resource_monitoring.py`、`src/octop/infra/execution/capacity.py` 和 `src/octop/infra/execution/resource_series.py`。

### 1.2 页面展示内容

分角色部署中，页面先展示 Worker 总览，再按 Worker 展示详情。

- Worker ready 数量和总数量
- 当前沙箱预留数与槽位上限
- 站点共享内存已预留、总预算和剩余内存
- Worker 状态、租约、每沙箱内存、预计可新增沙箱数
- 宿主机 CPU、可用内存、磁盘可用空间
- Docker 沙箱 CPU、内存和运行中沙箱数量
- 已加载专家、运行中任务
- 沙箱申请次数、P95 申请耗时和拒绝原因

拒绝原因有三种。

| 原因 | 含义 |
| --- | --- |
| `node_slots_full` | 该 Worker 的 `sandbox_slots` 已占满 |
| `shared_memory_full` | 站点共享沙箱内存预算不足 |
| `both` | Worker 槽位和共享内存均不足 |

每条时间序列都带有 `fresh`、`stale`、`missing` 或 `unavailable` 状态。时间序列由 Prometheus 查询结果和对应采集源的时间戳共同判断，零值会保留为有效数据，不会误报成缺失。

### 1.3 监控数据流

```text
Worker / Mosswork runtime
        |
        | /_cluster/resource-metrics，token 仅用于 Prometheus 抓取
        v
Prometheus <--- node-exporter（主机）
        <--- cAdvisor（Docker 沙箱）
        |
        v
GET /api/monitoring/timeseries -> 固定 PromQL 查询 -> Dashboard
```

运行时导出的指标包括 `mosswork_loaded_experts`、`mosswork_running_tasks`、`mosswork_running_sandboxes`、沙箱申请计数器和申请耗时直方图。cAdvisor 只保留 Mosswork 沙箱相关标签，避免把全部容器标签暴露给查询。

### 1.4 无 Prometheus 时的行为

- 普通分角色部署没有 Prometheus 时，趋势状态为 `unconfigured` 或 `unavailable`，数据库中的容量快照仍然可用。
- 原生桌面单体模式在 `MOSSWORK_DESKTOP=1`、未启用 Docker 隔离且没有 Prometheus 时，会使用 `psutil` 在请求时采样本机 CPU、可用内存和磁盘。采样间隔为 15 秒，最多保留 24 小时。
- 本地兜底只提供宿主机指标，不提供 Docker 沙箱指标、Worker 分布式指标或拒绝趋势。

### 1.5 监控配置

配置文件是 `$MOSSWORK_HOME/config.json` 的 `monitoring` 节，环境变量可以作为缺省来源。

```json
{
  "monitoring": {
    "prometheus_url": "http://prometheus:9090",
    "mountpoint": "/",
    "scrape_token_file": "/run/mosswork-monitoring/monitoring_token"
  }
}
```

| 配置 | 环境变量 | 说明 |
| --- | --- | --- |
| `monitoring.prometheus_url` | `MOSSWORK_RESOURCE_PROMETHEUS_URL` | 资源趋势查询的 Prometheus 地址，留空表示未配置 |
| `monitoring.mountpoint` | `MOSSWORK_MONITORING_MOUNTPOINT` | 磁盘趋势使用的宿主机挂载点，默认 `/` |
| `monitoring.scrape_token_file` | `MOSSWORK_MONITORING_TOKEN_FILE` | 内部指标抓取 token 文件 |

企业 Compose 监控覆盖会启动 Prometheus、node-exporter 和 cAdvisor。Prometheus 默认每 15 秒抓取，保留 7 天或 2 GB 数据。cAdvisor 需要 Docker socket、宿主机目录和特权容器权限，因此只适用于受信任的企业部署。

## 2. 沙箱如何控制

### 2.1 一个 Worker 有多少沙箱

这里的 Worker 是执行服务节点。每个启用 Docker 隔离的 Agent 在自己的工作区运行时使用独立沙箱，同一个 Agent 的运行时通常复用或唤醒已有沙箱。一个 Worker 可以有很多 Agent 记录，也可以有很多历史沙箱。监控页面统计的是当前存活或已预留的沙箱，不是 Agent 总数。

在分角色部署的默认准入策略下，一个 Worker 同时允许预留多少个沙箱，由 `MOSSWORK_NODE_SANDBOX_SLOTS` 决定。这个值是执行层的容量门槛，不是资源监控页面施加的限制。`resource_monitoring.py` 只读取容量快照和时间序列。实际拒绝发生在 `ExecutionRepo.reserve_sandbox_with_reason()`，原因会记录为 `node_slots_full`、`shared_memory_full` 或 `both`。

因此，如果 20 个 Agent 都已经启动并保持 Docker 运行时，通常会对应 20 个私有主沙箱。只有 20 个 Agent 配置但没有加载运行时，不会自动创建 20 个容器。空闲回收会停止容器并保留 volume，后续访问再唤醒原沙箱。

单个沙箱可以同时承载多少个任务，由 `MOSSWORK_NODE_TASKS_PER_SANDBOX` 决定。Worker 的任务容量公式是：

```text
Worker 任务容量 = sandbox_slots * tasks_per_sandbox
```

分角色 Compose 的默认值是：

```text
sandbox_slots       = 2
tasks_per_sandbox   = 1
node_capacity       = 2
sandbox_memory      = 256m
```

因此，在当前分角色默认准入策略下，一个 Worker 最多同时预留 2 个沙箱，每个沙箱 1 个任务，总共 2 个执行任务槽。真实运行时只会为需要工作区运行时的 Agent 创建沙箱，空闲运行时还会被回收，所以“最多 2 个沙箱”不等于“启动时就有 2 个容器”。这也不代表一个 Worker 只能配置或保存 2 个 Agent。

这个默认值来自低资源基线，适合小规模或开发环境。对于 20 个专家同时运行的目标，默认容量明显不足，不能作为生产并发配置。需要按预期的活跃专家数、单沙箱内存和宿主机余量重新配置，或拆分到多个 Worker。

### 2.2 站点总预算

每个沙箱预留的是完整的 Docker 内存上限。站点共享预算通常按下面的估算计算。

```text
默认共享内存预算 = sum(每个 Worker 的 sandbox_slots * sandbox_memory)
可新增沙箱数 = min(Worker 剩余槽位, floor(共享剩余内存 / 单沙箱内存))
```

如果显式设置 `MOSSWORK_SANDBOX_TOTAL_MEMORY`，它会作为站点共享预算覆盖按 Worker 计算的总和。预算是原子预留，不按当前 RSS 超卖。预留在 Docker 容器和初始化容器都确认停止后才释放。启动或停止遇到不确定错误时会保留预留，防止重复创建容器导致超卖。

### 2.3 Docker 隔离边界

当 `MOSSWORK_AGENT_ISOLATION=docker` 时，Agent 工作区在独立 Docker 沙箱中运行。当前实现固定了以下安全约束。

- `network_mode=none`
- 根文件系统只读，工作区使用独立 Docker volume
- `user=1000:1000`
- 丢弃全部 capabilities，开启 `no-new-privileges`
- `mem_limit=memswap_limit=单沙箱内存`
- 单沙箱 CPU 配额和 PID 上限
- 初始化容器与主沙箱共享同一笔内存预留，初始化容器最多使用 128 MiB，并限制为 16 个 PID
- Docker 主机必须报告 `MemoryLimit=true` 和 `SwapLimit=true`

运行时空闲回收默认是 300 秒，由 `MOSSWORK_RUNTIME_IDLE_SECONDS` 控制。回收会卸载闲置 Agent、停止沙箱并保留工作区内容，不会删除 Agent、对话记录或工作区卷。执行中、排队、审批等待、取消中和结果未知的运行时会受到保护。

### 2.4 分角色部署的配置位置

日常部署一般编辑 `/etc/mosswork.env`，然后按分角色部署文档执行 Worker 代次切换。Compose 默认值位于 `docker/enterprise/compose.roles.yml`。

| 配置 | 必要性 | 默认或约束 | 作用 |
| --- | --- | --- | --- |
| `MOSSWORK_AGENT_ISOLATION` | Worker 必需 | 必须为 `docker` | 启用 Worker 的 Docker 工作区隔离 |
| `MOSSWORK_SANDBOX_IMAGE` | Docker 隔离必需 | 企业 Compose 从应用镜像推导 | 创建沙箱使用的镜像 |
| `MOSSWORK_NODE_SANDBOX_SLOTS` | 必需 | `2`，范围 1..4096 | 一个 Worker 可同时持有的沙箱数 |
| `MOSSWORK_NODE_TASKS_PER_SANDBOX` | 必需 | `1`，范围 1..4096 | 一个沙箱可同时承载的任务数 |
| `MOSSWORK_NODE_CAPACITY` | 必需 | 必须等于前两项乘积 | Worker 总任务槽位 |
| `MOSSWORK_NODE_SANDBOX_MEMORY` | 必需 | `256m`，范围 6 MiB..1 TiB | 单沙箱 Docker 内存和 swap 上限 |
| `MOSSWORK_SANDBOX_TOTAL_MEMORY` | 初始化时需要 | 角色 Compose 默认 `512m` | 所有 Worker 的共享沙箱内存预算 |
| `MOSSWORK_RESOURCE_PROFILE` | 无显式 Worker 资源时使用 | `4g`、`8g` 或 `16g` | 初始化时提供一组保守的运行、排队和沙箱预算，控制主机入口要求该项 |
| `MOSSWORK_RUNTIME_IDLE_SECONDS` | 可选 | `300`，范围 1..86400 | 空闲运行时回收阈值 |
| `MOSSWORK_NODE_SANDBOX_NANO_CPUS` | 可选 | 1 核 | 单沙箱 CPU 配额，按 NanoCPU 表示 |
| `MOSSWORK_NODE_SANDBOX_PIDS_LIMIT` | 可选 | `128` | 单沙箱进程和线程总数上限 |

资源值还受到以下上限约束。单 Worker 的 `slots * tasks_per_sandbox` 不得超过 65536，站点总任务容量不得超过 65536，站点总沙箱内存不得超过 1 TiB。

### 2.5 多 Worker 的统一资源策略

多 Worker 站点可以在初始化控制面使用 `MOSSWORK_WORKER_RESOURCES` 提交每个节点的权威配置。示例：

```json
{
  "worker-a": {
    "sandbox_slots": 4,
    "tasks_per_sandbox": 1,
    "sandbox_memory": "512m",
    "sandbox_cpus": 2,
    "sandbox_pids_limit": 256
  },
  "worker-b": {
    "sandbox_slots": 2,
    "tasks_per_sandbox": 1,
    "sandbox_memory": "256m"
  }
}
```

这份 JSON 必须覆盖当前 Worker 拓扑，资源总和会写入执行库。更改已注册 Worker 的资源前，需要停止旧 Worker、取得停止证明，再运行 init 或对应的配置流程。动态 Worker 则在加入请求中提交同样的 `sandbox_slots`、`tasks_per_sandbox`、`sandbox_memory`、`sandbox_cpus` 和 `sandbox_pids_limit` 字段。

### 2.6 单体部署的区别

单体部署没有分角色 Worker 的执行租约和分布式容量追踪。启用 Docker 隔离时，单个沙箱的内存来自 `MOSSWORK_SANDBOX_MEMORY`，若未设置，隔离实现的缺省值是 `1g`。这种模式仍有 Docker 隔离边界，但资源监控页面可能显示 `untracked`，不能把它当成分布式 Worker 的槽位容量视图。

如果希望在当前分角色准入模型下让一个 Worker 同时运行 20 个 256 MiB 沙箱，至少需要把该 Worker 的 `sandbox_slots` 配为 20，并把站点共享沙箱预算按 `20 * 256 MiB` 以上配置，还要为 Worker、数据库和宿主机预留额外内存。这个示例说明当前执行准入如何工作，不代表资源监控页面应该承担限流职责。

## 3. Agent 自测

### 3.1 在线页面流程

管理员进入「管理 -> Agent 评测」，选择一个已启用的 `供应商/模型`、快速或完整套件和重复次数后启动评测。

- 快速套件运行内置销售汇总数据的 1 个用例
- 完整套件运行内置的 10 个用例
- 每个用例使用同一份输入和同一个选定模型，分别运行 baseline 和 candidate 两个版本；在线页面默认串行执行，不是两个请求同时发出
- 页面支持每版重复 1 到 3 次，用于发现输出波动
- 在线执行串行进行，每次尝试超时为 180 秒
- 离开页面后服务端任务继续运行，结果写入当前用户的 `agent-evals/<owner>/<run_id>` 目录

每次尝试都会创建独立 Agent、thread 和工作区，通过现有 HTTP API 与对话 WebSocket 执行。测试夹具写入工作区，Agent 完成后下载断言涉及的产物，再进行本地确定性判断。只要没有进入模型或工具执行前的失败状态，不会自动重放有外部副作用的不确定任务。

baseline 和 candidate 不是两个不同业务场景，而是同一个用例的两套专家版本。两侧共享用例提示、输入夹具和选定模型，但使用各自的 system prompt、技能版本及运行参数。正常发布验收应当是两侧都通过。baseline 通过而 candidate 失败表示回归，candidate 通过而 baseline 失败表示改善，若两侧都失败则优先排查模型、工具、沙箱、数据集或基础设施，不能直接判定 candidate 有问题。重复次数大于 1 时，报告还会标记同一侧结果的波动。

### 为什么需要两个版本

baseline 是当前已知可用的参照版本，candidate 是准备上线或准备发布的改动版本。两侧都跑同一个用例，才能判断失败是原本就存在，还是 candidate 新增的回归。只有运行 candidate 而没有 baseline 时，单次失败无法区分版本问题和模型、数据集、工具或基础设施问题。

candidate 由人工或发布流程准备，系统不会自动修改 baseline、自动训练 candidate，也不会根据一次评测结果自动生成新版本。常见流程是先在分支或测试配置中修改提示词、技能包、运行参数或代码构建，生成 candidate 文件，再用固定数据集运行评测。评测通过后才进入人工审核和发布流程。

### 版本差异和修改入口

版本定义由 `ExpertVersion` 校验，主要字段如下。

| 字段 | 作用 | 是否适合做对照差异 |
| --- | --- | --- |
| `system_prompt` | 专家的系统提示词，决定任务规则和行为边界 | 常见改动 |
| `skill_package_ids`、`skills_revision` | 绑定的技能包及其版本摘要 | 常见改动 |
| `template_name` | 专家模板，目前固定为 `general-assistant` | 可用于模板变更验收 |
| `temperature`、`max_tokens`、`max_iters` | 采样、输出和工具循环上限 | 可改，但应记录原因 |
| `model` | 版本默认模型 | 同一站点对照时建议保持一致 |
| `code_revision` | 代码构建标识 | 比较不同代码构建时使用 |

管理页面固定使用仓库内置的 `baseline.json` 和 `candidate.json`，位置是 `src/octop/infra/agent_eval/samples/sales_summary/`。页面选择的模型会覆盖两份版本文件中的 `model`，因此页面运行时两侧使用同一个已启用模型。要修改页面内置评测，需要修改这两份 JSON 以及必要的样例数据，然后重新构建和部署服务。

CLI 可以直接传入自定义版本文件和数据集。

```bash
mosswork agent-eval run \
  --server http://127.0.0.1:8088 \
  --token-file /private/test-token \
  --dataset /private/dataset.json \
  --baseline /private/baseline.json \
  --candidate /private/candidate.json \
  --output /private/eval-001
```

如果只比较提示词、技能或参数，两个版本可以连接同一个测试站。若比较不同代码构建，使用 `--candidate-server` 和 `--candidate-token-file` 指向候选测试站，并为两份版本填写对应的 `code_revision`。为了让结果可归因，同一轮对照应保持数据集、模型、权限、连接器和资源条件一致。

当前销售汇总样例中的 candidate 在系统提示词中故意要求正常输入只输出 `order_count`，而用例要求同时输出 `total_amount`。因此该样例预期演示 candidate 回归，并不是产品认为 candidate 应该失败。

### 3.2 用例和断言

当前内置数据集位于 `src/octop/infra/agent_eval/samples/sales_summary`。用例支持以下断言。

| 断言 | 检查内容 |
| --- | --- |
| `file_exists` | 产物文件存在 |
| `csv_columns` | CSV 包含指定列且没有重复表头 |
| `csv_number` | CSV 指定数据行的指定列等于目标数值 |
| `response_contains` | Agent 回复包含指定文本 |

输入和输出路径必须是安全的工作区相对路径。单个下载产物上限为 8 MiB。用例可设置 `review`，自动断言通过后仍标记为 `needs_review`，等待人工复核。

### 3.3 在线接口和结果

| 接口 | 作用 |
| --- | --- |
| `POST /api/admin/agent-eval/runs` | 启动评测，参数为 `model`、`suite` 和 `repeat` |
| `GET /api/admin/agent-eval/runs` | 当前管理员的历史记录 |
| `GET /api/admin/agent-eval/runs/latest` | 最近一次运行 ID |
| `GET /api/admin/agent-eval/runs/{run_id}` | 运行状态、manifest 和结果日志 |
| `GET /api/admin/agent-eval/runs/{run_id}/files/{name}` | 下载 `report.md` 或已声明的产物 |

结果状态包括 `running`、`completed`、`failed` 和 `interrupted`。单次尝试还会记录 `pass`、`fail`、`infra_error`、`needs_review` 或 `incomplete`。报告会计算可判定通过率，并标记回归、改善和重复运行波动。

输出目录包含：

```text
run.json       版本、数据集摘要和计划尝试
results.jsonl  追加写入的尝试事件和断言结果
artifacts/     Agent 生成并被断言引用的文件
report.md      可重建的 Markdown 汇报
```

### 3.4 CLI 与页面的能力差异

CLI 适合发布验收和两个测试站之间的版本对比。

```bash
mosswork agent-eval run \
  --server http://127.0.0.1:8088 \
  --token-file /private/test-token \
  --dataset /private/dataset.json \
  --baseline /private/baseline.json \
  --candidate /private/candidate.json \
  --output /private/eval-001
```

CLI 可以使用自定义数据集、版本文件、并发数和超时，也可以用 `--candidate-server` 比较两个不同代码构建。`mosswork agent-eval report <目录>` 可从已有 JSONL 重建报告，`sync-traces` 可将每次尝试关联到 Langfuse，并按需上传确定性断言分数。

页面在线运行使用内置数据集和内置 baseline/candidate 配置。页面中的“打开文件/打开目录”用于本地预览数据集或已有报告，不会把自定义数据集提交给在线执行接口。

## 4. 推荐验收流程

1. 先在分角色部署中核对每个 Worker 的 `sandbox_slots`、`tasks_per_sandbox`、`sandbox_memory` 和站点总预算。
2. 打开资源监控，确认 Worker 为 `ready`，共享预算和槽位预留符合预期。
3. 启动一个需要工作区写入的测试 Agent，确认 Docker 容器标签、内存上限、网络隔离和回收行为。
4. 用 Agent 评测快速套件做冒烟，再用完整套件和 `repeat=3` 检查回归和波动。
5. 对 `infra_error`、`incomplete`、`SANDBOX_MEMORY_EXHAUSTED` 或 `unknown` 先核对资源和执行状态，不将基础设施失败计入模型通过率。
6. 生产发布前保留 `run.json`、`results.jsonl`、`report.md` 和必要产物，Langfuse trace 只使用脱敏测试项目。

## 5. 当前边界与待处理项

### 已确认的实现边界

- 资源监控是只读观察和容量估算，不包含自动扩容、自动告警或自动调大预算。
- 资源监控页面本身不做沙箱准入。当前代码仍在 Worker 执行层实施 `sandbox_slots`、共享内存预算和执行任务容量，因此系统整体并非“只展示、不限制”。如果产品要求完全不因监控配置拒绝新沙箱，需要单独调整执行准入策略，不能只修改监控页面。
- Agent 自测在线任务由进程内的 `OnlineEvaluations` 管理，同一服务进程只允许一个在线评测。服务重启会使正在执行的评测进入中断状态，不能依靠它完成跨重启任务恢复。
- Agent 自测路由只在普通单体应用中安装。分角色的 Web/Worker 运行形态不应把该页面当作跨节点评测调度器。
- 在线页面只跑仓库内置的销售汇总套件，自定义数据集需要 CLI。
- 自测使用确定性断言验证产物和回复，不等于语义质量评估，也不覆盖完整压力、供应商限流、长时间稳定性和所有外部连接器副作用。

### 代码中需要关注的配置不一致

资源趋势配置和 Compose 使用 `MOSSWORK_RESOURCE_PROMETHEUS_URL`，而可选的 `/monitoring` Prometheus UI 代理在 `src/octop/api/app.py` 和 `src/octop/api/routers/monitoring.py` 中检查 `MOSSWORK_MONITORING_PROMETHEUS_URL`。标准监控 Compose 覆盖文件只设置前者，因此资源趋势可以正常读取，但嵌入 Prometheus UI 可能不会被挂载。部署验收时应分别检查 `/api/monitoring/timeseries` 和 `/monitoring/query`，不要只根据一个页面判断监控栈是否完整。

## 6. 代码索引

| 主题 | 主要文件 |
| --- | --- |
| 资源监控 API | `src/octop/api/routers/resource_monitoring.py` |
| Prometheus UI 代理 | `src/octop/api/routers/monitoring.py` |
| 容量计算 | `src/octop/infra/execution/capacity.py` |
| 时间序列查询 | `src/octop/infra/execution/resource_series.py` |
| 本地桌面采样 | `src/octop/infra/execution/local_resource_monitor.py` |
| 运行时指标 | `src/octop/infra/execution/resource_metrics.py` |
| 沙箱资源解析 | `src/octop/infra/execution/profiles.py` |
| Worker 注册和任务容量 | `src/octop/infra/execution/service.py` |
| 沙箱预留和释放 | `src/octop/infra/db/repos/execution.py` |
| Docker 隔离策略 | `src/octop/infra/backend/isolation.py` |
| Agent 在线自测 API | `src/octop/api/routers/agent_eval.py` |
| Agent 自测运行器 | `src/octop/infra/agent_eval/runner.py`、`online.py` |
| 断言和报告 | `src/octop/infra/agent_eval/spec.py`、`report.py` |
| 自测使用说明 | `docs/agent-eval.md` |
| 分角色资源配置 | `docker/enterprise/ROLES.md`、`docker/enterprise/compose.roles.yml` |
