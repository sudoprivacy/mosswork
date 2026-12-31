# 三层多机部署

所有 Worker 的环境文件统一设置 `MOSSWORK_SANDBOX_NETWORK=none`（默认）或 `bridge`。新增或迁入节点接单前须核对。默认桥可能访问内网并允许数据外发，切换需排空并重建全部 Worker。见[专家沙箱联网](README.md#专家沙箱联网)。

A 运行 Web、Control、一次性初始化、PostgreSQL 和通信服务。B、C 各运行一个 Worker，只有 Worker 挂载本机 Docker socket。员工始终使用 A 的一个 HTTPS 入口。A 停机会影响登录、管理和新任务。以下命令在对应主机的本地终端运行，两个 Worker 的资源参数分别按现场配置。

## 离线材料与网络

从 GitHub Release 安装时，选择同一 tag 的 `moss-server-multihost-<tag>.tar.gz`、`moss-server-multihost-images-<tag>.env`、`moss-server-images-<tag>-linux-amd64.tar.gz*` 的全部附件、独立的 `moss-server-postgres-<tag>-linux-amd64.tar.gz` 和 `SHA256SUMS.txt`。镜像超过单附件上限时，`.parts` 保存总片数，编号从 `.part000` 开始。下面在三台 Linux 主机各自的下载目录用 Bash 执行，`TAG` 取自交付单。

```bash
set -euo pipefail
: "${TAG:?请先设置交付单上的 tag}"
# 数豹发行包使用 PREFIX=shubao-，默认版使用空前缀。
PREFIX=${PREFIX:-}
verify() { awk -v asset="$1" '$2 == asset { print; found++ } END { if (found != 1) exit 1 }' SHA256SUMS.txt | sha256sum -c -; }
verify "${PREFIX}moss-server-multihost-${TAG}.tar.gz"
verify "${PREFIX}moss-server-multihost-images-${TAG}.env"
tar -xzf "${PREFIX}moss-server-multihost-${TAG}.tar.gz"
(cd moss-server-multihost && sha256sum -c SHA256SUMS)
images="${PREFIX}moss-server-images-${TAG}-linux-amd64.tar.gz"
if [[ -f "$images.parts" ]]; then
  verify "$images.parts"
  read -r count < "$images.parts"
  [[ $count =~ ^[1-9][0-9]{0,2}$ ]]
  parts=()
  for ((index=0; index<count; index++)); do
    printf -v part '%s.part%03d' "$images" "$index"
    verify "$part"
    parts+=("$part")
  done
  cat "${parts[@]}" | sudo docker load
else
  verify "$images"
  sudo docker load -i "$images"
fi
database="${PREFIX}moss-server-postgres-${TAG}-linux-amd64.tar.gz"
# Older releases include PostgreSQL in the main image archive.
if awk -v asset="$database" '$2 == asset { found=1 } END { exit !found }' SHA256SUMS.txt; then
  verify "$database"
  sudo docker load -i "$database"
fi
cat "${PREFIX}moss-server-multihost-images-${TAG}.env"
```

在后面的 A、B、C 私有环境文件中填写最后一条命令显示的镜像名与源码摘要。Release 提供的资料已经打包，可以从本节的网络表继续。自行构建部署材料时使用下面的源码打包命令。

Worker 注册、租约和未决任务的自动报警接入见 [Worker 故障报警](WORKER-ALERTS.md)。

交付人员在匹配镜像的源码根目录执行以下命令。用受信渠道交付外部摘要、生成的部署包和同一构建的 linux/amd64 离线镜像归档。包内含部署脚本、两个角色模板、私有环境文件样例和逐文件摘要。镜像单独分发。应用镜像须提供 `mosswork run --role control`。需要员工下载客户端时，另行分发同版本的客户端安装文件。

```sh
python3 tools/package_multihost.py moss-server-multihost.tar.gz
sha256sum moss-server-multihost.tar.gz
```

交付镜像为 Linux amd64。执行机使用 Linux amd64，控制机也可使用能执行 linux/amd64 镜像的 ARM64 Linux Docker 引擎。Apple Silicon 本机验收时，Docker Desktop 需要启用 amd64 仿真，并允许挂载选定的数据目录。部署需要 Bash、支持 Ed25519 的 OpenSSL、Python 3.10+、本地 Docker Engine 和支持 `config --format json`、`up --wait` 的 Compose v2。在各机对照可信摘要，解包本地文件并加载镜像。

```sh
sha256sum moss-server-multihost.tar.gz "$IMAGE_ARCHIVE"
tar -xzf moss-server-multihost.tar.gz
cd moss-server-multihost
sha256sum -c SHA256SUMS
sudo docker load -i "$IMAGE_ARCHIVE"     # IMAGE_ARCHIVE 为绝对路径
```

| 用途 | 网络配置 |
| --- | --- |
| 员工登录、HTTP、WebSocket 与流式响应 | 员工 HTTPS 代理指向 A 的 `127.0.0.1:8088`，保留升级头并关闭流式响应缓冲。 |
| Worker 注册、心跳、领任务、回报 | 另设私网 HTTPS 域名，证书 SAN 匹配该域名。由 A 的 TLS 代理仅将 `/_cluster/worker/` 前缀原样转发至 `127.0.0.1:8091`，保留 Authorization 头，限制来源为执行机。B、C 容器须能解析该域名并信任其 CA。 |
| Web 到运行时、Worker 到 DB 与通信 | 通过访问受控的加密专网开放 A → B/C 私网 `8088`、B/C → A 私网 `5432` 和 `8090`。A 上的 Web 和初始化进程使用容器网络地址 `http://control:8088`。Worker 仍需应用库连接和模型服务访问权限。 |

A 使用宿主机 Nginx 时，将包内 `multihost-nginx.conf.example` 复制到 Nginx `http` 配置所包含的站点目录，替换员工域名、Control 私网域名、两台执行机的实际出口 IP 和两套证书路径。若 A 调整了 `MOSSWORK_PORT`，同步修改员工站点的上游端口。员工客户端使用 `https://员工域名`，各执行机的 `MOSSWORK_CONTROL_URL` 填写 `https://Control私网域名`，将其证书颁发机构的 CA 文件安装到 Worker。用 `sudo nginx -t` 检查站点配置，通过后执行 `sudo nginx -s reload`。从员工入口访问 `/_cluster/worker/register` 预期返回 404。

## 从最终源码离线生成镜像

交付人员在全部改动归齐后，从该工作树重新运行 `python3 tools/export_public_source.py --output "$FINAL_SOURCE_DIR"`，在导出目录执行 `tar -czf "$SOURCE_ARCHIVE" -C "$FINAL_SOURCE_DIR" .`。两个变量均使用绝对路径，归档放在导出目录之外。记录经审核的源码包 SHA-256，将其随交付清单分发。未提交改动也由本次完整源码导出覆盖。

在 Linux amd64 构建机预载以下构建输入。构建缓存须能离线命中本次源码的锁文件。在材料准备机可执行表中的命令来填充缓存，将包含缓存的本地镜像和镜像 ID 一并交付。保留 npm、uv 和 Go 的缓存目录在对应构建镜像的文件系统中。

| 环境变量 | 所需本地材料 |
| --- | --- |
| `NODE_BUILD_IMAGE` | Node 20 与 npm。使用最终源码的 `dashboard/` 执行 `npm ci --no-audit`，保留 root 的 npm 缓存。 |
| `PYTHON_BUILD_IMAGE` | 与最终运行环境使用相同的系统、Python 3.12 ABI 和解释器路径，包含 uv。在最终源码根目录执行 `uv sync --locked --no-dev --extra browser --extra local-embedding`，保留其完整 uv 缓存和构建依赖。 |
| `RUNTIME_IMAGE` | 已验证可运行企业浏览器、系统工具、Node 和 Python 的 linux/amd64 企业基础镜像，含 UID 1000 及 `/opt/moss-browser`。构建会清空 `/app`，从最终源码重建 Python 环境、工作区组件和 dashboard，并以 UID 1000 执行浏览器验证。 |
| `GO_BUILD_IMAGE` | 使用通信服务 `go.mod` 所需版本的 Go，在 `services/communication` 执行 `go mod download`，保留完整模块缓存。 |
| `IM_RUNTIME_IMAGE` | 通信服务兼容的 linux/amd64 系统层，含 UID 1000 与可写媒体目录。构建以本次源码重编译并替换通信二进制。 |

构建机还需本地 `postgres:17.11-bookworm` 和支持传统本地构建器的 Docker Engine。将五个变量设为实际已加载的镜像引用，在解开的部署包目录运行以下命令。脚本先比对源码包 SHA-256，构建过程使用 `--network=none`、npm 与 uv 离线模式、Go 本地模块缓存。依赖缺失会使构建退出，补齐相应缓存后用新的输出目录重试。

```sh
bash build-multihost-images.sh "$SOURCE_ARCHIVE" "$EXPECTED_SOURCE_SHA256" "$NEW_OUTPUT_DIR"
(cd "$NEW_OUTPUT_DIR" && sha256sum -c SHA256SUMS)
```

导出前，构建脚本按镜像 ID 启动最终应用镜像，以 UID 1000 运行镜像内的 Python，读取自带的 `Asia/Shanghai` 时区数据。`timezone-check.txt` 记录镜像 ID 和预期结果 `Asia/Shanghai 2026-12-04T08:00:00+08:00`。时区缺失或偏移错误会终止导出。

分发生成的 `images.tar.gz`、`images.env`、`image-ids.txt` 和经可信渠道核对的 `SHA256SUMS`。`images.env` 给出应用及通信镜像标签和 `MOSSWORK_SOURCE_SHA256`。在 A 的私有环境文件填写这三项，在每台 Worker 填写应用标签和同一源码摘要。预检从本地镜像元数据读取源码摘要并逐一比对。交付人员另需核对三机的实际镜像 ID 和 `image-ids.txt`。

## A 控制机

以下准备命令只用于全新实例。路径可替换。示例地址使用文档网段，请按实际私网修改。

```sh
sudo bash prepare.sh --data /srv/mosswork --env /etc/mosswork-control.env
sudo sh -c 'cat multihost-control.env.example >> /etc/mosswork-control.env'
sudoedit /etc/mosswork-control.env
sudo python3 multihost.py credentials /root/mosswork-node-keys runtime-worker runtime-worker2
sudo install -o 1000 -g 1000 -m 0400 /root/mosswork-node-keys/node-registry.json /srv/mosswork/secrets/node-registry.json
sudo install -o 1000 -g 1000 -m 0400 /root/mosswork-node-keys/runtime-grant-private.pem /srv/mosswork/secrets/runtime-grant-private.pem
```

将 `MOSSWORK_APP_IMAGE`、`MOSSWORK_IM_IMAGE` 设为已加载的匹配镜像标签。设置 A 的私网 IP、员工可访问的 `MOSSWORK_COMPANY_URL`、实际 Worker 拓扑和首节点地址。保留 `prepare.sh` 生成的数据库账号密码与通信密钥。注册表保存各节点 token 的 SHA-256，每个 Worker 只领取自己的 token。使用站点的机密分发渠道，将对应 token、A 的 `im_identity` 和 Control 站点 CA 分别交给 B、C。`im_cursor`、注册表和其他节点的 token 留在 A。

`credentials` 同时生成一对用于运行时范围授权的 Ed25519 PEM 密钥。Control 使用私钥签发与员工、实例、节点代次、放置版本、请求路径和方法绑定的短期授权。将 `runtime-grant-public.pem` 分发到每台 Worker，Web 只转发授权。三机预检打印的公钥 SHA-256 必须一致。轮换时先暂停需要授权的请求，在全部 Worker 安装新公钥，在 Control 安装配对私钥，重建相应容器并核对指纹后开放入口。

```sh
sudo python3 multihost.py config control /etc/mosswork-control.env
sudo python3 multihost.py preflight control /etc/mosswork-control.env
sudo python3 multihost.py bootstrap control /etc/mosswork-control.env
sudo python3 multihost.py start control /etc/mosswork-control.env
curl -fsS http://127.0.0.1:8091/api/health/ready
curl -fsS http://127.0.0.1:8088/api/health/ready
```

`config` 渲染配置并检查地址映射。`preflight` 核验私有文件、节点清单、本地镜像架构及角色能力，输出可供三机比对的镜像 ID。`bootstrap` 仅接受空 PostgreSQL 目录，等待数据库就绪、迁移通信库、交互创建管理员，然后执行角色初始化。若中途失败，保留数据，按日志从失败步骤继续。`start control` 启动持久服务，日常启动与初始化各有独立入口。

## B、C 执行机

各机使用自己的私网地址、节点 ID、启动随机值，以及实际应用镜像标签和私网 Control HTTPS 域名。`MOSSWORK_DATABASE_URL` 填 `postgresql://mosswork_app:<应用密码>@<A私网IP>:5432/mosswork`，使用 A 的应用库凭据。节点 ID 对应 A 拓扑和注册表中的同一个键。每台 Worker 单独填写本机的沙箱资源参数。在主机受保护的暂存目录中接收文件后执行以下步骤。

```sh
sudo install -d -m 0700 /srv/mosswork
sudo install -d -o 1000 -g 1000 -m 0700 /srv/mosswork/app /srv/mosswork/secrets
sudo install -o 1000 -g 1000 -m 0400 node.token /srv/mosswork/secrets/node.token
sudo install -o 1000 -g 1000 -m 0400 im_identity /srv/mosswork/secrets/im_identity
sudo install -o 1000 -g 1000 -m 0444 control-ca.pem /srv/mosswork/secrets/control-ca.pem
sudo install -o 1000 -g 1000 -m 0444 runtime-grant-public.pem /srv/mosswork/secrets/runtime-grant-public.pem
sudo install -m 0600 multihost-worker.env.example /etc/mosswork-worker.env
stat -c %g /var/run/docker.sock
python3 -c 'import secrets; print(secrets.token_hex(16))'
sudoedit /etc/mosswork-worker.env
sudo python3 multihost.py config worker /etc/mosswork-worker.env
sudo python3 multihost.py preflight worker /etc/mosswork-worker.env
sudo python3 multihost.py start worker /etc/mosswork-worker.env
```

`node.token` 是分配给本机的 `<节点ID>.token`。把上面输出的组 ID 和随机值分别填入 `MOSSWORK_DOCKER_GID` 与 `MOSSWORK_WORKER_BOOT`。启动前，向各机分发 A 已初始化的应用配置及其引用的插件、知识文件、客户端文件，保留 UID 1000 的读写权限。Worker 预检要求 Docker 的 `MemoryLimit` 和 `SwapLimit` 均为真。先启动首节点，再启动第二台，两机应用镜像 ID 应与 A 一致。

**发布来源对象默认复用 A 的 PostgreSQL 应用库。** schema v38 按 SHA-256 保存发布清单和它引用的不可变文件。将 `source_objects` 随应用库一起备份。各节点可从共享存储按摘要读回并校验对象。使用 S3 时，通过站点私有 Compose 覆盖文件向所有读写这些对象的服务注入同一个 `MOSSWORK_SOURCE_S3_BUCKET`、适用的 `MOSSWORK_SOURCE_S3_ENDPOINT` 和所需的 AWS 身份凭据。备份时保留库中的发布记录和桶内 `source/sha256/` 对象。已有发布切换后端前，先按摘要复制并校验历史对象。两种部署都需要按实例单独备份可写工作区卷、SQLite 记忆和任务检查点。

若 Worker 所在服务器报告 `SwapLimit=false`，本包的 `preflight` 和 `start worker` 会在启动服务前退出。直接用 Compose 启动本版本 Worker 时，应用在确认容器身份、注册和续租之前检查 Docker 能力，启动失败并记录 `Docker sandbox isolation requires MemoryLimit=true and SwapLimit=true`。该节点无法进入 `ready`，其本地工作区保持原位。A 单独运行 Web、Control、PostgreSQL 和通信服务时无需此能力。由宿主机运维启用内存与交换空间计量，重启后执行 `docker info --format 'MemoryLimit={{.MemoryLimit}} SwapLimit={{.SwapLimit}}'`，两项均为 `true` 后再重新运行预检和现场唤醒验收。

`MOSSWORK_NODE_SANDBOX_SLOTS`、`MOSSWORK_NODE_TASKS_PER_SANDBOX` 和 `MOSSWORK_NODE_SANDBOX_MEMORY` 分别是本机的沙箱数量、每个沙箱的任务并发和单沙箱内存。每个 Worker 默认最多运行 30 个工作容器。单容器并发为 1 时只需要设置 `MOSSWORK_NODE_SANDBOX_SLOTS`，并发大于 1 时将 `MOSSWORK_NODE_CAPACITY` 设为前两项的乘积。各 Worker 可以按本机实际资源独立配置，旧环境未设置任务并发时按 1 兼容读取。可在原机用下列命令核对 token 摘要与 A 注册表中本节点的记录。

```sh
sudo python3 -c 'import hashlib,pathlib; print(hashlib.sha256(pathlib.Path("/srv/mosswork/secrets/node.token").read_bytes().strip()).hexdigest())'
```

## 存量升级、维护和回退

### 维护前盘点

维护前可用新镜像的一次性 CLI 和只读应用库账号试跑 `mosswork execution workspaces`，或加 `--node NODE` 按节点查看。先在同版本的旧库副本上核对兼容性。保留 `user_id`、`agent_id`、`instance_id` 和由旧拓扑算出的 `legacy_node`。在原节点用 `docker volume inspect VOLUME` 核对卷名和 `mosswork.agent.id` 标签，留存原账号读到的文件路径和 SHA-256。

若出现 `run mosswork run --role init with this build before starting web/worker`，说明该 CLI 要求库版本与镜像匹配。此时可用只读账号在旧应用库的 `psql` 会话执行以下查询，按旧分片规则列出每个实例的来源节点，再与原机卷逐项对账。把 `init` 留到全局维护窗口。

```sql
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT value FROM settings WHERE key = 'execution.workers';
WITH topology AS (
  SELECT array_agg(node_id ORDER BY node_id COLLATE "C") AS nodes
    FROM jsonb_object_keys((SELECT value::jsonb FROM settings WHERE key = 'execution.workers')) AS old(node_id)
)
SELECT a.user_id, a.agent_id, a.id AS instance_id,
       CASE WHEN u.role IS NULL OR u.role = 'admin' THEN nodes[1]
            ELSE nodes[1 + ((a.user_id - 1) % cardinality(nodes))::int] END AS legacy_node
  FROM agents a LEFT JOIN users u ON u.id = a.user_id CROSS JOIN topology ORDER BY a.id;
SELECT node_id, incarnation, container_id, state FROM execution_nodes WHERE role = 'worker' ORDER BY node_id;
COMMIT;
```

### 初始全局维护窗口

1. 预先在隔离环境演练恢复。升级旧主机上的 Web、Worker 二进制及共享库时，安排一次覆盖所有旧节点的全局维护窗口。关闭写入口，暂停定时、消息等写入来源。用**与旧库匹配的 CLI** 执行 `mosswork execution nodes`，记录每台旧 Worker 的节点 ID、完整 `incarnation` 和容器 ID。
2. 对每台旧 Worker 执行 `mosswork execution drain --node NODE --incarnation GENERATION`，等在途任务结束，停止该代次的 Worker、沙箱和初始化容器，保留容器供检查。在原机用可检查本地 Docker 的一次性维护容器执行 `mosswork execution confirm-stop --node NODE --incarnation GENERATION`。在同一停写窗口备份 A 的业务库、通信库、配置、密钥和媒体，以及各原机的应用目录、卷、SQLite 记忆和任务检查点。
3. 沿用原密码和密钥，在 A 的 `MOSSWORK_REMOTE_WORKER_URLS` 中保留经盘点的旧节点集合，逐一核对 ID 与实际原机的对应关系。在原业务库执行一次 `docker compose --env-file /etc/mosswork-control.env -f compose.control-host.yml run --rm --no-deps initialize`。首次启用放置时，初始化将有停止证明的每个旧节点的真实停止代次写入 `execution.legacy_stop.<节点ID>`。用 `SELECT key,value FROM settings WHERE key LIKE 'execution.legacy_stop.%' ORDER BY key;` 逐节点比对步骤 1 的完整 `incarnation`。缺项或代次不符时保持停写，核查原机证据。

### 同机继续与逐实例试点

1. 在 A 的维护容器执行 `mosswork execution stage-legacy AGENT...`，参数为本批已核对旧拓扑、原卷及内容摘要的 `agent_id`，用空格分隔。该命令在一个事务中登记整批实例沿用原节点，放置版本为 1。保留原机 Docker 卷和应用目录，给每台升级的 Worker 设置新的 `MOSSWORK_WORKER_BOOT` 后启动。未登记的旧实例继续返回 `workspace_migration_required`。
2. 在员工入口放行前，让原账号打开实例并读回先前的文件，核对摘要，再用 `mosswork execution workspaces --node NODE` 核对实际登记的卷、节点和版本。`stage-legacy` 只登记数据库归属。Worker 创建沙箱时会检查本机原卷，缺卷直接报 `workspace_volume_missing`。保留故障实例停写，核查原机与备份，禁止补建同名空卷。已通过核验的实例可先恢复使用。
3. 跨机试点逐个进行。暂停该实例写入，等执行、待审批和取消中的任务处理完毕。在 A 的维护容器运行 `mosswork execution freeze-workspace AGENT --target TARGET_NODE --source-boot SOURCE_INCARNATION` 并保存返回的 challenge。**已经同机续跑的实例须使用 `execution nodes` 显示的当前源代次。** 激活恢复还要求这个源代次的节点级停止证明。按上节步骤 2 排空和确认停止源节点，给同节点其他实例安排相应停机窗口。冻结单个实例不能代替这份证明。
4. 将本次一致快照恢复到目标节点的工作区卷、记忆和检查点目录。独立恢复机构核验 challenge、目标机器与在线代次、卷标签和源/目标摘要，签发 `restored-snapshot-v1`。在 A 提交证明后，用 `workspaces` 核对目标节点、`active` 和递增后的版本。用原账号读回标记并完成新任务，再开始下一个实例。

### 失联、重新登记与回退

旧机失联时保持原归属。在独立故障域取得一致副本，由宿主或虚拟化管理机构核实整机已关机且禁止重启，或已销毁，并签发 `external-isolation-v1`。先提交隔离证明，再提交对应实例的恢复证明。`MOSSWORK_RECOVERY_TRUST_FILE` 应列出可信集群标识、节点与物理机的映射及两类机构的 Ed25519 公钥。以下命令假定 A 已将信任文件和待提交的证书放入证据目录，并授予容器 UID 1000 读取权限。

```sh
sudo docker compose --env-file /etc/mosswork-control.env -f compose.control-host.yml run --rm --no-deps \
  -v /srv/mosswork-evidence:/evidence:ro -e MOSSWORK_RECOVERY_TRUST_FILE=/evidence/trust.json \
  initialize mosswork execution apply-certificate /evidence/certificate.json
```

受理整机外部隔离证明后，**旧节点 ID 永久封禁**，更换启动随机值也不能重新登记。保全证据与可恢复副本，撤销旧 token。硬件复用前擦除旧容器、卷、应用数据和凭据，复核可用内存、沙箱槽位以及 `MemoryLimit`、`SwapLimit`。在 A 用 `mosswork execution add-worker --node NEW_ID --origin NEW_ORIGIN` 登记全新节点 ID 和未占用的私网地址。同步更新 A 的拓扑和节点注册表，为新 ID 配发独立的新 token，并更新恢复机构的机器映射。新 Worker 领取现有集群授权公钥，配置新的启动随机值和复核后的容量，通过预检后启动。保留旧 ID 的隔离记录和原实例的迁移凭据。

常规 token 轮换也需先排空受影响节点，同步更新 token 与 Control 注册表中的摘要，重建挂载了被替换文件的容器。`unknown` 任务用 `mosswork execution inspect RUN_ID` 对照模型与外部工具回执，再用 `mosswork execution reconcile` 结算。需要回退时，先确认新路径停止写入。已有新文件、任务或外部结果时，先冻结并核对增量，再恢复相互匹配的库、卷、镜像及路由。

### 执行中断后的回执核对

在高级设置的执行节点页找到未决任务，记录 `run_id`。在配置了本站应用数据库的一次性维护容器执行 `mosswork execution inspect RUN_ID`。`run` 给出员工、专家、线程、原节点、代次和状态。`models` 中每个 `reservation_id` 对应一笔待核实的用量。`tools` 中每个 `operation_id` 对应一次待核实的动作。专家工具额外显示 `tool_name` 和原始调用参数的 `arguments_sha256`。摘要可以识别参数，实际写入结果要在目标系统或隔离后的工作区单独核对。

先取得与原代次匹配的停止或隔离证明，再准备证据 JSON。以下示例对应仅有一次文件操作未决的情形。把操作号、路径、摘要和行数替换成现场实测值。有模型预留时，在 `models` 中以预留号为键填写实际消耗的非负整数 token 数。

```json
{"reason":"已从停止写入的卷读回文件，确认仅增加一行，后续步骤被中断", "models":{}, "tools":{"harness:CALL_ID":{"path":"threads/THREAD_ID/report.txt","sha256":"实测文件摘要","lines":1}}}
```

运行 `mosswork execution reconcile RUN_ID --outcome failed --evidence evidence.json`，再用 `inspect` 确认终态。此命令记录审计与结算结果。需要继续业务时，由员工从已核实的步骤发起新的请求。无法取得第三方回执时保留 `unknown`，向负责该系统的人员索取记录。直接重复整个任务可能再次发送消息、扣费或写文件。

## 现场签收

数据库 schema v36 的恢复签发材料见[工作区恢复证明说明](docs/design/workspace-recovery-certificates.md)。在独立验证主机运行包内 `verify_workspace_restore.py`，由恢复验证机构签发 `restored-snapshot-v1`。宿主或虚拟化管理机构负责 `external-isolation-v1`，绑定真实机器、节点代次、容器、平台事件号和核验时间。两类机构分别保管自己的 Ed25519 私钥。维护容器的信任文件按证明类型配置对应的原始公钥 Base64，并绑定集群和节点机器标识。Control 的 PEM 授权密钥用于在线请求。验证主机使用恢复机构的独立密钥。

| 场景 | 记录的证据 |
| --- | --- |
| 正常工作及空闲唤醒 | 两名员工经同一 HTTPS 入口分别在所属 Worker 写不同标记。记录卷、节点、任务号和文件摘要。实际观察两边沙箱 `exited` 且 `OOMKilled=false`，再用原账号读回旧文件、完成现场模型新任务并重连查看历史。核验两账号间的文件隔离和同事消息。 |
| 单节点、双节点停止 | 分别停 B、C，验证另一台员工重新登录并完成任务。两台全停时验证入口仍就绪、重新登录、用户管理、历史查询与离线节点列表。保留员工入口实际 HTTP 状态及任务结果。 |
| 分区与接管 | 仅心跳丢失时保持旧归属。分别记录告警、隔离、恢复点、读回原文件和新任务成功的时间。核查旧机返回后的迟到写入、外部操作次数和实际 RTO/RPO。 |
