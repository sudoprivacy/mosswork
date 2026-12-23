# 企业资源监控

在 Dashboard 打开 **管理 → 资源监控**。管理员可以查看，其他运维账号由管理员授予 **查看监控** 权限。容量快照读取执行库。启用采集后，页面同时显示宿主机、Docker 沙箱和运行时趋势。

## 启用单宿主机采集

本配置适用于一套 Mosswork 独占监控范围的 Linux Docker Engine。单机有多个 Worker 时，它们共享宿主机指标，沙箱和应用指标按 Worker 归属。cAdvisor 需要以特权容器方式读取 Docker 和 cgroup。三个采集服务仅接入 Compose 的监控网络，均无宿主机端口映射。

### Release 安装包

单机 Release 安装器在首次安装和 `--upgrade` 时默认启用采集。镜像随安装包导入，已有站点沿用原 `.env`。安装后使用安装目录下的 `start.sh` 和 `stop.sh` 管理应用与采集组件。具体命令见[一键安装](INSTALL.md#一键安装)。

### 源码 Compose

应用镜像需包含本功能。沿用当前部署已有的环境文件、项目名、Compose 覆盖参数和升级流程，并在其基础上添加对应的两个监控 Compose 文件。
监控覆盖文件自带 Prometheus 内网地址。Prometheus 首次启动时自动生成抓取凭据并存入专用卷，Mosswork 以只读方式挂载，后续升级继续使用该卷。现有部署可以直接沿用升级前的环境文件。

| 当前入口 | 追加文件（按顺序） |
| --- | --- |
| `compose.yml` | `compose.monitoring.yml`、`compose.monitoring-monolith.yml` |
| `compose.roles.yml` | `compose.monitoring.yml`、`compose.monitoring-roles.yml` |

例如单体部署，从仓库根目录运行以下命令。

```sh
sudo docker compose --env-file /etc/mosswork.env \
  -f docker/enterprise/compose.yml \
  -f docker/enterprise/compose.monitoring.yml \
  -f docker/enterprise/compose.monitoring-monolith.yml config -q
sudo docker compose --env-file /etc/mosswork.env \
  -f docker/enterprise/compose.yml \
  -f docker/enterprise/compose.monitoring.yml \
  -f docker/enterprise/compose.monitoring-monolith.yml up -d --wait
```

分角色部署使用原有的 profile，并按 [分角色部署、备份与恢复](ROLES.md) 执行 Worker 代次切换。Prometheus 每 15 秒采集，保留 7 天历史，存储保留上限为 2 GB。离线部署提前加载 Compose 指定的三份镜像。

磁盘面板默认显示根分区 `/`。如果 Docker 数据目录位于独立分区，把对应的宿主机挂载点填到 `$MOSSWORK_HOME/config.json` 的 `monitoring.mountpoint`，重启应用后生效。宿主机挂载变化后重建 node_exporter。非默认 Docker 数据目录可通过 Compose 的 `MOSSWORK_DOCKER_ROOT` 覆盖，缺省为 `/var/lib/docker`。

自接 Prometheus 时，可在同一配置文件中设置 `monitoring.prometheus_url`。自管抓取凭据时，`monitoring.scrape_token_file` 填凭据文件的绝对路径。缺省字段沿用部署值，既有监控环境变量仍可作为缺省来源。普通部署缺少 Prometheus 地址时按原生桌面采集或未配置状态显示，数据库预算和节点槽位仍可读取。

单体模式显示宿主机和沙箱实测指标，使用分角色执行跟踪的部署另有预算、槽位和执行中任务统计。

## 验收

以下命令中的 `docker compose` 沿用启用时的环境文件和 Compose 参数。

```sh
docker compose exec prometheus promtool check config /etc/prometheus/prometheus.yml
docker compose exec prometheus promtool query instant http://localhost:9090 'up'
docker compose exec prometheus promtool query instant http://localhost:9090 'mosswork_running_sandboxes'
```

1. 确认三个抓取任务为 `up=1`，分角色部署中每个启用的 Worker 都有运行时抓取目标。
2. 打开 Dashboard，确认可用内存、磁盘和 CPU 有采样，启动一个工作区并对照 Docker 查看沙箱实测数据。CPU 速率需要至少两次采样。
3. 在启用预算的测试部署中，将容量用到只剩一份额度，同时为两个不同专家申请新沙箱。确认只有一份新增预留，另一份收到可重试响应，并在拒绝趋势中出现实际原因。沙箱确认停止后重试。
4. 暂停一个采集器，确认相应监控值转为过期且保留采样时间，恢复后数据更新。

回退时使用启用监控时的参数停止并移除 `prometheus`、`node-exporter` 和 `cadvisor`，再使用原有 Compose 参数按对应升级流程更新应用服务。下次启用可复用 `prometheus_data` 与 `monitoring_credentials` 卷。
