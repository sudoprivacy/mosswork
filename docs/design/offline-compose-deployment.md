# moss-server 全容器离线部署方案

适用平台为 Linux amd64。本文描述离线包的部署行为和签收条件。逐机安装命令、材料交接和故障恢复步骤见[包内运维手册](../../docker/enterprise/offline/README-运维.md)。

## 1. 运维拿到什么，执行什么

GitHub Actions 为每个发行版本生成同一个离线包。交付人员把包上传到每台目标服务器。运维解压后只编辑站点配置，在各机指定角色运行脚本。Web、Control、Worker、PostgreSQL、通信服务和支持 HTTP、HTTPS 的入口代理全部由本机 Docker Compose 管理。迁移和初始化也运行在一次性容器中。专家沙箱由所属 Worker 通过该机的 Docker Engine 按需创建。

运维在包内 README 先按机器数量选择安装方式。只有一台服务器时，在样例配置填入服务器私网地址、数据盘和一个本机节点 `worker-a`，执行 `sudo ./deploy.sh --role all-in-one --node worker-a`。该组合在同一 Docker Engine 上启动控制机的全部服务和第一个 Worker，首个专家的工作区直接归属 `worker-a`。

三台服务器首次安装时，控制机选 `control-host`，包含 `pg`、`communication`、`control`、`web` 和 `edge`。其余两台各选择 `worker`。在各机解包并准备好下述站点材料后执行相应命令。

```bash
# 各机解压后进入包目录。首次安装从样例生成配置，填入本站地址和目录。
cp config/site.env.example config/site.env
$EDITOR config/site.env

# 控制机 A
sudo ./deploy.sh --role control-host

# 执行机 B
sudo ./deploy.sh --role worker --node worker-a

# 执行机 C
sudo ./deploy.sh --role worker --node worker-b
```

首次安装前需确定员工入口、Control 私网地址和数据盘。HTTP 内网站点可直接填写私网 IP，选择 HTTPS 的入口需提供与域名或 IP 匹配的证书。控制机首次部署把每台 Worker 的专属安装材料写入 `/data/moss-server/enrollment/outbox/<节点ID>.tar`。运维经站点已有的受保护渠道将对应文件放入目标机 `/data/moss-server/enrollment/inbox/`，目录限 root 访问。`--node worker-a` 自动选取 `worker-a.tar`，核对站点、节点和签发方后安装。站点管理员从首次初始化的控制机读取站点身份指纹，通过独立可信渠道交给执行机运维核对。单机安装时脚本直接在本机完成首节点材料交接。公共离线包可整包分发。

## 2. 安装器职责

宿主机脚本核验包、检查 Docker 和磁盘、按角色加载镜像。管理容器负责解析站点配置、签发和校验角色材料、生成本机 Compose 项目。数据库迁移、连接探测和执行节点核验均使用包内工具。[部署入口](../../docker/enterprise/offline/deploy.sh) · [角色渲染](../../docker/enterprise/offline/render.py) · [离线打包器](../../tools/package_offline_compose.sh)

### 运维目录与兼容范围

新装默认在每台主机的 `/data/moss-server` 保存 `.env`、本机的 `docker-compose.yml` 和四个日常入口。由 `status.sh` 查看本机角色，`stop.sh`、`start.sh` 在维护窗口停启，`upgrade.sh --bundle` 接收与站点兼容的离线交付物。签收需从交付归档和安装目录分别核对脚本、参数、受管角色、实际挂载与缺失备份时的行为。

历史多角色布局在 `/etc/mosswork` 保存站点配置、角色记录、指纹、签发材料和本机编排，在 `/opt/moss-server/current` 保留活动版本，角色数据位于原 `DATA_ROOT`。路径兼容的验收对象是同一个站点及其原有角色、代次与卷。用旧布局 fixture 核对升级前后的项目名、站点指纹、用户配置、数据挂载与工作区归属；同时存在多套记录或身份冲突时不得自动选站。旧包继续按其版本手册使用 `deploy.sh`、`init.sh`。

## 3. 包结构与 GitHub 发包

```text
moss-server-<version>-linux-amd64/
  README-运维.md
  架构说明.md
  deploy.sh                   安装、启动、验证及状态查询
  init.sh                     单独执行对应角色的初始化
  start.sh / stop.sh          启停本机已安装角色
  status.sh                   本机状态，Control 机可查询节点
  upgrade.sh                  --bundle 接收离线归档或解包目录
  config/site.env.example     运维复制并修改的入口
  compose/                    签发、渲染、迁移和探测脚本
  VERSION                     含 v 前缀的发行标签
  images.tsv                  镜像角色、标签和镜像 ID
  images/                     应用、通信、PostgreSQL 和代理的离线镜像
  desktop-clients/            同版本客户端安装器
  clients.sha256              客户端文件摘要
  manifest.json               版本、Git 提交、架构、源码摘要、各镜像 ID
  SHA256SUMS                  包内文件摘要
```

安装器将脚本、样例和镜像清单保存到 `/data/moss-server/releases/<version>`，本机运行配置写入 `/data/moss-server/docker-compose.yml`。部署完成后，`/data/moss-server/current` 指向生效版本。镜像归档仅在原包内，再次加载缺失镜像时需要原包。站点配置与密钥、数据盘上的数据库和应用文件、Docker 工作区卷须配套备份。

GitHub Release 的单附件必须小于 2 GiB。本次验收镜像的三个分片合计约 2.67 GiB，仅镜像就已超过上限。建议 CI 先生成并校验**完整归档**，再按分发渠道交付同一份字节内容。

| 渠道 | 交付体验 |
| --- | --- |
| GitHub Release | 小包直接下载。超限时上传 1 GiB 分片、可信整包及分片摘要、`fetch-bundle.sh`。交付人员在联网机运行一次下载脚本，脚本按序合包、校验并输出一个可上传的 `.tar.gz`。支持从已下载有效分片继续 |
| 现有 COS 发行渠道 | 发布完整 `.tar.gz`，在 GitHub Release 说明给出同版本的整包入口及独立摘要。客户如需单击下载可走这个入口 |
| 离线服务器 | 接收一个完整归档和可信渠道提供的整包摘要，验证、解压、本地 `docker load`，使用 `pull_policy: never` 启动 |

交付人员在联网机取得 Release 中的 `fetch-bundle.sh` 后执行 `bash fetch-bundle.sh --tag "$TAG" --output ./delivery`。目标机收到完整包后执行 `tar -xzf "moss-server-${TAG}-linux-amd64.tar.gz"`，进入同名目录即可操作。下载脚本、包名与展开目录均使用含 `v` 前缀的完整发行标签。

CI 复用同一个源码导出构建镜像，固定第三方镜像 digest，写入 manifest。镜像按角色分别归档，Worker 主机只加载应用镜像，避免改动同机其他业务的 PostgreSQL 标签。发现同名标签指向不同镜像时，在修改前报告差异。候选构建提供仅生成和验证包的手工入口，供 PR 验收。正式版本再由发行流程发布 Release 和 COS。仓库现有客户端发行流程可继续供客户端下载；离线包随附同版本的 Windows 与 macOS 客户端，校验值见 `clients.sha256`。

## 4. 角色、配置与连接

| `--role` | 本机启动内容 | 依赖与初始化责任 |
| --- | --- | --- |
| `all-in-one --node ID` | `control-host` 加本机 `worker` | 初始化一次站点，在控制面就绪后登记并启动本机 Worker，等待节点就绪 |
| `control-host` | PG、通信、Control、Web、入口代理 | 默认控制机组合，按依赖顺序完成全站初始化 |
| `pg` | PostgreSQL | 为新站点准备业务库、通信库与专用账号，验证已有库归属及版本 |
| `communication` | 通信服务 | 连接通信库，待通信库迁移完成后接流量 |
| `control` | Control 和按需运行的初始化作业 | 拥有业务迁移、管理员首次建立、角色拓扑和注册表的初始化责任 |
| `web` / `edge` | Web / 入口代理，可各自安装 | 要求配置可达的 Control、数据库及通信地址。Web 检查站点配置，代理检查监听地址与上游，启用 HTTPS 的监听器额外验证证书 |
| `worker --node ID` | 一个 Worker，后续由它启动沙箱 | 接收本站分配的凭据，校验 Docker、工作区及容量，注册并续租至就绪 |

每次命令只操作本机。控制机组合是默认入口。分机部署时同一包支持 `./deploy.sh --role pg`、`--role control`、`--role web` 等单独调用。Compose 中的服务名只用于同机容器。跨机连接使用安装目录的 `.env` 中的显式地址、端口及协议。有多台控制面主机时，先在指定站点管理机执行一次 `./init.sh --prepare-site`，向每台机器分发按角色裁剪的材料。具体顺序为 `pg` 就绪 → `control --defer-init` 准备 → `init.sh --role control --migrate-only` 完成两库迁移 → `communication` 就绪 → `init.sh --role control` 完成初始化并开放 Control → `web`、`edge`、`worker`。迁移作业只依赖数据库可达，通信服务启动不必等待 Control 提供 HTTP 服务。

Edge 与 Worker 使用 Linux host 网络，在所有 IPv4 接口监听。Edge 取两个 URL 的端口，按完整的 `WEB_ENDPOINT`、`CONTROL_ENDPOINT` 转发。Worker 取 `WORKERS` 中本节点的端口，本机就绪探针访问回环地址，Web 使用节点私网 IP 和端口。Web、Control、自部署 PG 和通信使用 `宿主端口:容器端口` 发布，目标容器端口分别为 8088、8088、5432、8090。同一宿主机上所有角色的监听端口必须互异。

下例按一台控制机、两台执行机填写。将示例地址换成本站可达的 RFC 1918 IPv4。员工侧 DNS 将员工域名指向 Edge。

```dotenv
SITE_ID=office
DATA_ROOT=
EDGE_IP=10.20.0.10
PUBLIC_URL=https://moss.example.com
CONTROL_URL=https://control.internal.example.com:8091
PG_ENDPOINT=10.20.0.10:5432
IM_ENDPOINT=10.20.0.10:8090
WEB_ENDPOINT=10.20.0.10:18080
CONTROL_ENDPOINT=10.20.0.10:18081
WORKERS='[{"id":"worker-a","ip":"10.20.0.11","port":18088,"sandbox_slots":2,"tasks_per_sandbox":1,"sandbox_memory":"256m"},{"id":"worker-b","ip":"10.20.0.12","port":18088,"sandbox_slots":2,"tasks_per_sandbox":1,"sandbox_memory":"256m"}]'
```

Worker 签名包绑定站点、节点、Control 入口、Edge 地址和后端端点，携带本节点 token、运行时授权公钥、通信身份及应用库凭据。内部 Control CA 随节点包分发。站点签发私钥留在管理机，Control 接收独立的运行时签名私钥和节点 token 摘要，PG 管理员密码只交给 PG。接收机独立核对站点指纹并验签。Worker 服务挂载本机 Docker socket 以管理沙箱。

### 4.1 内网 HTTP 与 HTTPS

同一个包按 `PUBLIC_URL` 和 `CONTROL_URL` 分别生成员工入口和 Worker 注册入口，两项以 URL 中的协议为准。样例配置默认 HTTPS。受控内网可用同一私网 IP 的两个端口完成安装，运维只需将下面两项写入站点配置。

```dotenv
PUBLIC_URL=http://10.20.0.10:8080
CONTROL_URL=http://10.20.0.10:8091
```

| 站点配置 | 运维材料与可达性 |
| --- | --- |
| 员工 HTTP、Control HTTP | 员工浏览器和桌面客户端填写第一个地址，Worker 使用第二个。跳过 TLS 证书、私钥和 CA 的生成、分发及挂载。员工登录密码、会话和节点令牌在相应链路上以明文传输，适用于能限制接入的内网或加密专网 |
| 员工 HTTPS、Control HTTP | 配置员工域名证书，在私网监听 Worker 注册端口。员工浏览器通过同源 HTTPS/WSS 使用 Web，Web 负责转发到后端 |
| Control HTTPS | Worker 核验服务端的证书链、有效期和域名或 IP。公共 CA 使用镜像系统信任库，内部 CA 通过节点材料分发。员工入口可独立使用 HTTP 或 HTTPS |

员工入口拒绝 `/_cluster` 和 `/_cluster/` 下的请求。Control 入口仅为来自已配置 Worker IP 的 `/_cluster/worker/` 请求转发到私网 Control。Worker 使用 HTTP 域名时，NodeChannel 固定连接签发的 `EDGE_IP`，保留 URL 的 Host 并关闭环境代理和重定向。使用 HTTPS 域名时，Compose 将域名映射到签发的 Edge 地址，Worker 按 URL 中的主机名验证证书。两种协议均使用独立节点 token、代次和租约。[离线探针](../../docker/enterprise/offline/checks.py) · [Worker 客户端](../../src/octop/infra/execution/node_channel.py)

**验收条件**。空证书目录下以 HTTP 完成单机首次安装，再将第二台 Worker 通过私网 HTTP 接入并执行任务。用公信或站点 CA 验证 HTTPS，证书过期或主机名不匹配时连接失败。混合模式覆盖员工 HTTPS、Control HTTP。所有模式检查错误 token 被拒绝、员工入口屏蔽集群路由、注册和续租成功、Web 能访问 Worker，并记录实际外部端口。

### 4.2 从一台服务器扩为多台 Worker

1. **保留首台服务器的站点和节点身份。** 单机模式从第一天就使用原站点的 PostgreSQL、控制机私网地址和独立节点 ID。安装器为控制面和 Worker 生成各自的应用目录、凭据挂载以及可达的运行时端口。只有 Worker 容器可读本机 Docker socket。预检从容器验证地址，逐个检查员工入口、Control、Worker 的宿主绑定是否冲突。注册表、公钥和节点身份持久化到站点目录。
2. **在控制机登记新机。** 运维在持久配置 `/data/moss-server/.env` 的 `WORKERS` 中追加 `worker-b` 的地址、端口和容量，执行 `sudo /data/moss-server/current/deploy.sh add-worker --node worker-b`。安装器调用现有 `mosswork execution add-worker` 增量写入数据库拓扑，复用站点签名密钥，追加新节点 token 摘要和代理来源规则。脚本验证配置实际生效后，输出节点材料路径和待验证状态。`add-worker` 只对新增项执行变更。ID、地址冲突或超出现有 16 个 Worker 的上限时，在写入前报错。[节点登记](../../src/octop/infra/db/repos/execution.py)
3. **在新机安装。** 上传相同版本的离线包，将第 2 步签发的 `worker-b.tar` 放入新机的受限 `inbox`，再执行 `sudo ./deploy.sh --role worker --node worker-b`。新增节点所需的站点地址、协议、容量和运行时公钥随已签发材料传递。已有 Worker 继续按各自的节点 ID 续租。相同参数重跑可补齐未完成步骤并复用已签发材料。
4. **验证扩容完成。** 在控制机执行 `sudo /data/moss-server/status.sh`，应同时看到两个 `ready` 的节点。先让原员工读回 `worker-a` 上的标记文件，再在验收配置中使原节点的可用槽位占满，让另一测试员工创建专家，检查其归属为 `worker-b` 并完成文件写入、读回。新节点可以承接新建专家，已有专家与其卷继续按原归属访问。[实例选点](../../src/octop/infra/db/repos/execution.py)

上述 `add-worker` 组合操作适用于签发机与运行中的 Control 同机，自动重载限本机运行中的 Edge。若 Edge 拆机，须另行交接新 `edge.tar` 并同步站点配置，在 Edge 机重新渲染后对运行中的 Nginx 执行 `nginx -t` 和 `nginx -s reload`。每台机器使用自己的部署锁。Web 使用 `WORKERS` 数组首项作为默认节点，扩容时保留原顺序并在末尾追加。

依赖就绪后从 Web 机运行 `sudo ./deploy.sh check --role web` 检查 PG、通信、Control 及每个 Worker。从 Worker 机运行 `sudo ./deploy.sh check --role worker --node worker-b` 检查节点状态、原工作区卷、PG、通信以及带本节点凭据的 Control 路由。该探针不延长租约。最终在 Control 机运行 `sudo ./deploy.sh status` 核对注册代次和就绪状态。

## 5. 首次部署、独立初始化与再次启动

默认的 `deploy.sh` 完成预检、按需加载镜像、初始化及启动。需先部署后初始化的维护窗口，使用以下两个入口，同一套步骤负责默认和分步两种模式。

```bash
sudo ./deploy.sh --role control-host --defer-init
sudo ./init.sh --role control-host
sudo ./deploy.sh status --role control-host
```

| 阶段 | 可观察结果 |
| --- | --- |
| 预检 | 核验整包、架构、Docker 与 Compose 能力、端口和磁盘、文件权限、TLS、角色依赖。Worker 核验 `MemoryLimit`、`SwapLimit` 和 socket 组权限。失败时指出主机、配置项与修复动作 |
| 准备 | 写入本机独立的配置与数据目录，加载本机角色需要的镜像。PG 可先启动。`--defer-init` 到此返回 `waiting_init`，员工入口保持关闭 |
| 初始化 | 等待 PG 就绪，用一次性容器完成通信与应用迁移、管理员与拓扑初始化。首次管理员凭据仅在受限路径领取。Worker 初始化只做本节点检查、注册及租约核实 |
| 开放服务 | 通信与 Control 健康后启动 Web，代理最后开放流量。Worker 须在 Control 显示 `ready` 且本机就绪探针通过。状态命令执行本机 Compose 的 `ps -a`，当本机 Control 正在运行时还会执行 `mosswork execution nodes` |

初始化按站点 ID 和 schema 版本判断。用数据库锁防止两台机器同时执行全局初始化。每步提交后记录结果，重跑前核实数据库、密钥和实际容器状态。初始化中断后重跑同一条命令从已确认的步骤续跑。正常重跑保留管理员密码、签名密钥、节点身份和已有卷。发现未识别的存量库或缺失的原卷时停在预检，输出升级或恢复指引。

控制面服务按 Compose 策略重启。Worker 配置为 `restart: "no"`，再次部署会比对数据库代次、租约、本机容器身份和健康状态。普通初始化中断可在原机用原角色重跑。遇到 `recovery_required`，从节点记录取完整 `incarnation`，在原 Worker 机排空在途任务，停止并保留原 Worker、沙箱和初始化容器，再从包目录运行：

```bash
# NODE 为节点 ID，GENERATION 为数据库记录中的完整 incarnation
sudo ./deploy.sh recover-worker --node "$NODE" --incarnation "$GENERATION"
sudo ./deploy.sh check --role worker --node "$NODE"
```

恢复入口先运行 `mosswork execution confirm-stop`，凭 Docker 证据轮换代次并启动。容器身份或停止证据不符时保持原归属，卷缺失时从匹配的站点备份恢复。状态为 `unknown` 的外部操作需按原操作号核对。具体的 Compose 排空和检查命令见[运维手册](../../docker/enterprise/offline/README-运维.md#中断与-worker-恢复)。

## 6. 实施与签收

### 数据库模式与升级备份

包内 PG 由该机的 `pg` 角色托管，即使单独部署在数据库主机，也要按同一站点核对 PGDATA、两库和账号。外部 PG 使用站点签发的 `db`、`im_db`，固定匹配 `mosswork_app/mosswork` 与 `im_app/mosswork_im`。签发机生成独占的 `0600` SQL 文件，DBA 用 `psql -X` 建立两套新对象。四个名称在修改前须全部空闲。SQL 只在新库收紧 PUBLIC 授权，应用账号只在各自库有迁移权限。共享实例的其他库连接权限由 DBA 的接入规则控制。应用机以 `--role communication,control,web,edge` 或各单角色运行，本地编排省去 PG 服务和数据挂载。签收覆盖原口令登录、异库拒绝、共享库 ACL、新角色限制和重名拒绝。两库真实业务迁移、跨机 TLS 及备份恢复另行验收。[DBA 操作步骤](../../docker/enterprise/offline/README-运维.md#external-pg) · [SQL 生成器](../../docker/enterprise/offline/external_pg.py)

升级前在同一停写窗口备份两库、各角色文件、媒体、站点密钥、执行节点代次和全部专家卷。包内 PG 留存逻辑备份或可恢复的一致快照，外部 PG 留存 DBA 交付的备份编号和恢复验证。业务库与通信库迁移为两次独立操作。任一阶段失败都要核对两库的实际版本，连同已写入的新数据决定恢复点。以原镜像、两库和同批次卷在隔离环境完整还原，并由原员工验证登录、会话、附件、专家文件及新任务，才可签收回退。[升级前备份清单](../../docker/enterprise/offline/README-运维.md#upgrade-backup)

### 旧单体迁移的支持边界

1. 识别源拓扑。Release 单体的 `moss-server` 或源码单体的 `mosswork` 承担原应用与执行，同一 `.env` 文件名也会出现在这两类布局。核对服务、挂载、原版本和凭据来源。即使在一台主机，多角色 `all-in-one` 也有独立的 Control 和 Worker。
2. 冻结旧站全部写入。备份两库、环境文件、密钥、媒体、应用数据、专家卷和 `enterprise_workspaces` 等实际使用的额外挂载。恢复旧版本副本验证数据基线。使用独立站点、空库和空目录可走新站安装；旧数据继续保留在原备份。
3. 若业务要求沿用旧数据，必须在隔离副本演练用户及专家 ID 映射、原卷与节点归属、通信密钥和媒体、Enterprise 工作区的承接，以及回退。旧单体没有离线签发身份和原分布式执行者的停止证明。`initialize.py` 会拒绝有用户表但缺少匹配站点记录的库；在这项检查之前，安装入口可能已经运行通信迁移。`stage-legacy` 只登记有旧拓扑和停止证明的实例，无法导入单体身份或复制内容。
4. 以原账号验证权限、历史消息和附件，逐卷比对旧文件摘要，再执行新任务，核对回执和实际 Worker。记录源/目标版本、两库版本、恢复点和差异。当前可确认的范围是识别、备份准备及独立新站路径。生产单体原地转换、无损数据接管和数据库回退效果仍需对应版本的完整演练。[操作步骤](../../docker/enterprise/offline/README-运维.md#monolith) · [单体 Release 编排](../../docker/enterprise/compose.release.yml) · [业务库初始化](../../docker/enterprise/offline/initialize.py)

### 交付验收

| 交付步骤 | 验收条件 |
| --- | --- |
| 组包与候选 CI | 从指定提交生成归档。GitHub 分片重组后的文件与 CI 原包摘要一致。缺片、乱序或损坏在安装前报错，候选流程可独立取包验证 |
| 安装器与初始化 | 在禁外网的新 Linux 环境从一个目录完成安装。宿主机使用 Docker，未安装 Python 或数据库客户端也能操作。分别验默认一键、分步初始化、两次重复执行和迁移中断重跑 |
| 单机首装及原地扩容 | 在同一台 Linux 上用 `all-in-one` 完成首笔专家任务。保留原库和工作区，按 §4.2 添加第二台机器，验证原专家读回及新专家执行。重复登记和中断重试后核对同一节点、同一套凭据；观察原 Worker 在途任务的结果 |
| 两种传输协议 | 验证员工入口与 Control 的 HTTP/HTTP、HTTPS/HTTPS 和两个混合组合。跨机 HTTP 使用真实内网地址、空证书目录；HTTPS 覆盖正确和错误证书。逐项检查浏览器与桌面登录、注册续租、流式响应及任务执行 |
| 控制机与双 Worker | 本机控制面所有角色都跑容器，两台指定 Linux 服务器各跑一个 Worker。员工从同一 Web 登录，两台 Worker 各完成一笔任务并读回原文件。保留实际镜像 ID、Compose 服务列表和就绪结果 |
| 真正的分角色部署 | 把 PG 或 Web 移到单独机器，用同一个包按角色启动。验证使用私网地址、角色专属凭据和文件授权，单角色操作只创建所选服务 |
| 存量保护及故障恢复 | 在测试数据副本上覆盖端口冲突、镜像标签冲突、Docker 能力缺失、控制机重启、Worker 失联与恢复。重跑后原管理员、密钥、卷和历史可核对，其他 Compose 项目不受影响 |

首期签收覆盖单机、首次多机、单机原地扩容和按角色拆机。最后由一名未参与研发的运维人员，仅凭交付包内 README、站点配置及对应凭据材料，在目标机断网时从校验包到执行首笔任务；记录所用命令、节点就绪和工作区读回结果。下载渠道和客户端安装器版本由发行交付单标明。
