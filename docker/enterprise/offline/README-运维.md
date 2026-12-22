# moss-server 离线部署操作手册

运维收到 Linux amd64 离线包后，先在每台目标机核验并解压归档，再准备站点配置，最后在对应主机运行安装命令。本手册使用 Bash 和 Docker Compose v2。单机和双机示例中，A 为 `192.168.10.10`，B 为 `192.168.10.11`。三机示例另列各机地址。请替换为现场的地址、节点名和安装目录。[架构说明](架构说明.md)

**首次接包**依次阅读[交付文件清单](#package-files)、[安装目录和配置](#site-config)、[本机角色选择](#role-selection)，再按下表进入对应流程。

| 当前要做什么 | 从哪里开始 | 在哪台机器执行部署 |
| --- | --- | --- |
| 只有 A，首次上线整套服务 | [第 1 节](#first-install)，完成 1.1–1.4 和 1.6 | A 使用 `all-in-one --node worker-a`。 |
| A、B 都已规划，首次上线 | [第 1 节](#first-install)，完成 1.1–1.6 | 先在 A 首装，再将已签发的节点包交给 B，在 B 安装 `worker-b`。 |
| A 已上线，现在接入新执行机 | [第 2 节](#expand) | 先在 A 登记一个新节点，再在新机安装 Worker。首装已预登记的节点直接使用原凭据。 |
| PG 独占一机、应用四角色一机、Worker 独占一机 | [三机首装](#three-hosts) | 在应用机签发，依次启动数据库机、应用机、执行机。 |
| PG、通信、Control、Web、Edge 各有指定主机 | [首装与角色拆分](#首装与角色拆分) | 先在签发机准备材料，各主机按依赖顺序安装自己的角色。 |
| 客户直接交付两个库及各自账号或连接串 | [接入客户给定的两个库](#customer-pg) | 在签发机录入两套连接，由 Control 核对归属并迁移表结构。 |
| DBA 提供既有 PostgreSQL 实例供新站使用 | [外部 PostgreSQL 首装](#external-pg) | 签发机生成 SQL，DBA 创建两个专用空库，应用机显式选择不含 `pg` 的角色。 |
| 已有服务，需要换包或从旧单体迁入 | [识别安装](#installation-layout) → [升级备份](#upgrade-backup) 或 [旧单体迁移](#monolith) | 先核对原编排和数据归属，再选择维护流程。 |

<a id="package-files"></a>

## 收到包后先核对哪些文件

GitHub Actions 的 `offline-compose-v0.0.19-linux-amd64.zip` 是下载外包装。打开后将同一批的 `moss-server-v0.0.19-linux-amd64.tar.gz` 和 `.tar.gz.sha256` 一同交给运维。每台主机先在归档所在目录校验整包摘要，再解压进入 `moss-server-v0.0.19-linux-amd64/`。外层的 `fetch-bundle.sh` 供联网交付机从正式 Release 取回分片，已拿到完整归档时直接校验即可。[核验和解压命令](#unpack)

| 解包后的文件 | 用途 |
| --- | --- |
| `README-运维.md`、`架构说明.md` | 本手册列操作步骤，架构说明列网络方向、数据归属和依赖关系。 |
| `VERSION`、`manifest.json` | 查看版本、平台、四个镜像身份、源码归档 SHA-256 和 Git 提交。交接分支候选包时，将 `manifest.json` 的 `revision` 与本次 Actions 运行的提交对照。 |
| `SHA256SUMS`、`images.tsv`、`clients.sha256` | 分别用于校验包内文件、将四类镜像对应到 Docker 引用和配置摘要、校验两份桌面安装程序。在解包根目录可运行 `sha256sum -c SHA256SUMS`。 |
| `compose/image-check` | 离线核验主机上的 Linux amd64 镜像。Docker 返回索引或清单 ID 时，首次核验会读取本机镜像归档流。无需修改镜像存储设置。 |
| `config/site.env.example` | 首装模板。运维复制为同目录的 `site.env`，填写站点地址和按 Worker 配置的资源清单。 |
| `deploy.sh`、`init.sh` | 部署本机指定角色，检查连通性或登记新节点。分步部署时用 `init.sh` 签发站点材料、运行迁移和初始化。 |
| `start.sh`、`stop.sh`、`status.sh`、`upgrade.sh`、`verify.sh` | 日常启停和查询从安装目录调用。升级时在每台主机的**新包解压目录**执行 `upgrade.sh --site`。`verify.sh` 为已装镜像补齐核验记录，用于核验记录丢失后的恢复。 |
| `lifecycle.sh` | 上述五个运维脚本共用的实现，由脚本加载。 |
| `images/app.tar.gz`、`images/im.tar.gz`、`images/pg.tar.gz`、`images/edge.tar.gz` | 四个离线镜像依次用于应用（Web、Control、Worker、初始化与专家沙箱）、通信服务、PostgreSQL 和 Nginx。安装器按本机角色导入所需镜像。`images/sizes.tsv` 记录每个归档的准确未压缩字节数，安装与升级的磁盘估算直接读取它；没有该文件的旧包才解压一次计数。 |
| `desktop-clients/mosswork-company-macos-arm64-0.0.19.dmg`、`desktop-clients/mosswork-company-windows-amd64-0.0.19.exe` | 随版本交付的两个完整桌面安装程序。Web 安装时校验并复制到本机 `DATA_ROOT/desktop-clients/`，供员工从登录页下载。 |
| `compose/manage.py`、`compose/provisioning.py`、`compose/render.py`、`compose/checks.py` | 安装器分别用它们协调安装操作、签发与校验角色材料、生成本机编排、检查监听端口和跨机连接。 |
| `compose/init-databases.sh`、`compose/initialize.py` | 前者在包内 PG 首次初始化时建库和账号，后者在 Control 的一次性作业中检查站点身份并初始化业务。 |
| `compose/lifecycle_package.py`、`compose/lifecycle_worker.py` | 运维脚本分别用它们校验升级包和原角色记录、排空 Worker 并取得停止证明。 |
| `config/customer-pg.json.example`、`compose/customer_pg.py`、`compose/check_customer_pg.py` | 客户供库配置示例。签发机读取两套连接，Control 用独立作业核对数据库归属和迁移权限。 |
| `compose/external_pg.py`、`compose/restore_monolith.py` | 仅在对应流程使用。前者为外部 PostgreSQL 的 DBA 生成建库 SQL，后者用于把旧单体备份迁入多角色站点。 |
| `compose/migrate_resources.md`、`compose/site_backup.md` | 旧资源逐机盘点与迁移、全站停写备份与恢复。对应 Python 脚本位于同一目录。 |

每台机器的 `docker-compose.yml`、`installed.json`、`releases/`、`current` 和站点凭据在安装过程中生成。保留原交付归档及摘要，以便在新增角色或恢复主机时重新导入镜像。

安装目录下的 `verify.sh` 应指向 `current/verify.sh`。如果同名文件、目录或其他链接已占用该路径，安装或升级会保留原内容并停止。请先确认其用途并移到其他位置，再重试原命令。

<a id="site-config"></a>

## 首装改哪份配置，装好以后改哪里

| 位置 | 什么时候用 | 运维操作 |
| --- | --- | --- |
| 解包目录的 `config/site.env.example` | 新机准备阶段 | 保留样例，从这里复制首装配置。 |
| 解包目录的 `config/site.env` | 该机首次签发或安装 | 填写本站拓扑。安装目录尚无配置时，安装器将它以 `0600` 复制为安装目录的 `.env`。 |
| 签发机安装目录的 `customer-pg.json` | 选择 `PG_MODE=customer` 时 | 用包内 `config/customer-pg.json.example` 填写两个数据库的连接，权限为 `0600`。其他机器只领取本角色的签名包。 |
| 安装目录的 `.env` | 从首次签发或安装起 | 这是该机持续使用的配置。已有此文件时安装器直接读取它。后续从新解包目录重跑也沿用原配置。 |

例如，选择安装到 `/srv/moss-server` 后，配置路径为 `/srv/moss-server/.env`。默认安装到 `/data/moss-server` 时，对应路径就是 `/data/moss-server/.env`。运维也可以在首装前直接准备好安装目录的 `.env`。如果交付方还在**解包目录顶层**放了 `.env`，并且安装目录尚无配置，安装器优先从这份顶层文件复制，其次读取 `config/site.env`。标准交付包只带模板。

在新机的解包目录运行以下两行，再按选定拓扑填入实际值。多机使用相同的 `SITE_ID`、入口、服务地址和 Worker 清单，每台机器可有自己的数据路径。上线后在各相关主机用 `sudoedit /实际安装目录/.env` 维护配置，按相应部署或扩容步骤重新生成编排、应用变更。安装器创建的 `docker-compose.yml` 供 Compose 使用，重新部署会刷新它。

```bash
cp config/site.env.example config/site.env
vi config/site.env
```

**安装目录和数据目录分别指定。** `--install-dir` 选择本机管理目录，里面有 `.env`、编排、脚本、版本和身份材料。使用规范的专用绝对路径，目录名可用字母、数字、下划线和短横线，例如 `/srv/moss-server`。新站首次将样例的默认数据路径用于自定义安装根时，也会随安装根调整。配置中 `DATA_ROOT=` 留空，安装器会把 `/srv/moss-server/data` 写入该机的持久配置。若数据单独挂盘，可填写另一条专用路径，例如 `DATA_ROOT=/mnt/moss-data/site-a`。Docker 管理的专家卷另在本机 Docker 数据目录。已有数据的站点沿用原根目录和原卷，变更存储位置按迁移流程操作。

<a id="role-selection"></a>

## 在命令中指定安装目录和本机角色

在每台新机的**解包目录**执行安装命令。在每台机器的 Bash 中给 `ROOT` 赋值，重新登录时再设置一次。下面示范自定义路径，使用默认路径时将它改成 `/data/moss-server`。表中是不同主机或拓扑的选项。省略 `--install-dir` 时，新站默认使用 `/data/moss-server`；省略 `--role` 时，默认组合为 `control-host`。

```bash
ROOT=/srv/moss-server
```

| 本机分工 | 从解包目录执行 | 本机常驻服务 |
| --- | --- | --- |
| 单机全套 | `sudo ./deploy.sh --install-dir "$ROOT" --role all-in-one --node worker-a` | pg、communication、control、web、edge、worker-a |
| 控制面和数据库合机，Worker 独立 | `sudo ./deploy.sh --install-dir "$ROOT" --role control-host` | pg、communication、control、web、edge |
| 独立数据库机 | `sudo ./deploy.sh --install-dir "$ROOT" --role pg` | pg |
| 数据库在别处，应用四角色合机 | `sudo ./deploy.sh --install-dir "$ROOT" --role communication,control,web,edge` | communication、control、web、edge |
| 独立执行机 | `sudo ./deploy.sh --install-dir "$ROOT" --role worker --node worker-a` | worker-a |

单个角色可选 `pg`、`communication`、`control`、`web`、`edge`、`worker`。同机的多个角色用英文逗号连接。凡含 Worker，都要用 `--node` 指定 `WORKERS` 内属于本机的 ID，例如 `worker-a`。独立部署各角色前须签发并交接材料。采用数据库机、应用机、执行机三台时，在应用机先执行 `sudo ./init.sh --install-dir "$ROOT" --role communication,control,web,edge --prepare-site`，按顺序交付材料、启动数据库、启动应用、最后启动 Worker。[三机首装与验收](#three-hosts)

本机安装成功后，可以从任意工作目录执行 `sudo "$ROOT/status.sh"` 和 `sudo docker compose --project-directory "$ROOT" ps`，核对本机实际运行的角色。后续章节以默认目录演示，自定义安装时把命令及凭据交接路径中的 `/data/moss-server` 一并替换为本机的 `ROOT`。从解包目录运行 `deploy.sh` 或 `init.sh` 时，每次都传入选定的 `--install-dir`。

<a id="installation-layout"></a>

## 先识别安装，再选择运维入口

在交付包或原安装的副本中查看 Compose 服务名、站点配置和安装记录。两种产品布局都可能有 `.env` 和 `docker-compose.yml`。

| 安装形态 | 识别依据 | 使用入口 |
| --- | --- | --- |
| 多角色统一目录 | 默认运维目录为 `/data/moss-server`。本机 `.env` 保存站点配置，`docker-compose.yml` 显示本机角色。核对安装记录中的站点、角色和 Worker ID。 | 该布局的运维入口见下表。 |
| 历史多角色离线包 | 签发机或角色机有 `/etc/mosswork/site.env`、`site.fingerprint`、`installed.json`、`compose.json`，对应 `/opt/moss-server/current/deploy.sh`。单台 Worker 机的编排可以只有一个节点。 | 升级前保留原 `SITE_ID`、项目名、各机数据根和原卷。在原目录运行原版 `current/deploy.sh status` 核对服务。 |
| 旧单体企业部署 | Release 编排 `compose.release.yml` 的应用服务名为 `moss-server`，源码编排 `compose.yml` 为 `mosswork`。常见配套服务为 `postgres`、`communication`、`enterprise`。应用容器同时挂载旧应用目录和 Docker socket。 | 原地升级继续使用 `install-moss-server.sh --upgrade`。仅在改为多角色部署时使用[旧单体迁移](#monolith)。 |

以下示例均以新装默认目录为准。自定义安装在部署时传 `--install-dir /绝对路径`，后续在对应目录操作。历史多角色包若只交付 `deploy.sh`、`init.sh`，按原版手册操作。已适配新入口的历史多角色站点可在原安装目录执行脚本，核对链接解析到原来的配置、编排与数据。

| 从任意目录执行（默认安装根） | 时机 |
| --- | --- |
| `sudo /data/moss-server/status.sh` | 列出本机角色及容器状态。若本机 Control 运行中，同时列出全站节点、租约与代次。不导入、不核验镜像。Docker 不可用、`installed.json` 无法解析、已记录角色在本机没有容器，或本机存在未登记的容器时，均以非零状态退出并说明原因。 |
| `sudo /data/moss-server/verify.sh` | 为已安装版本所需的镜像补齐核验记录。核验记录（`安装目录/.image-checks/`）被清空或丢失后，启动、停止、升级入口也会自动补齐；也可在恢复前单独执行本脚本。 |
| `sudo /data/moss-server/stop.sh` | 先关闭员工流量。脚本排空本机 Worker、核对代次和停止证明后停止本机常驻服务。多机时先处理各 Worker，保持 PG、Control 和节点入口可达。 |
| `sudo /data/moss-server/start.sh` | 按 PG、通信与 Control、Web 与 Edge、Worker 的依赖关系恢复，在原节点读回验收文件。 |
| 在新包解压目录运行 `sudo bash ./upgrade.sh --site` | 按[升级步骤](#site-upgrade)安排维护窗口。同一批包，每机执行一次，先后顺序不限，默认自动生成同一批次编号。 |

<a id="first-install"></a>

## 1. all-in-one 首次部署（单机或多机）

`all-in-one` 指 **A 本机**运行 Edge、Web、Control、通信、PostgreSQL 和一个 Worker。多机首装时，额外执行机只运行各自的 Worker。所有员工使用 A 的同一个入口。

<a id="prerequisites"></a>

### 1.1 在 A 和每台执行机检查环境

目标机使用 Linux amd64、Docker Engine、Docker Compose v2，以及 Bash、tar、gzip、sha256sum、flock 和 GNU coreutils。Worker 使用本机 Docker socket，要求 Docker 支持内存及 swap 限额。在每台目标机检查平台、Compose 和数据盘挂载。下面约定有管理员权限的账号用 sudo 运行 Docker，示例数据盘挂载点为 /data。

```sh
sudo docker info --format '{{.OSType}}/{{.Architecture}} memory={{.MemoryLimit}} swap={{.SwapLimit}}'
sudo docker compose version
df -h /data
ip -4 addr show
sudo docker info --format '{{.DockerRootDir}}'
sudo ss -lnt
```

执行机应显示 `linux/x86_64` 或 `linux/amd64`，且 `memory=true swap=true`。需要预先准备 Worker 能访问的模型服务、模型名称及凭据，供员工任务验收。

| 命令选项 | 怎样判断 |
| --- | --- |
| `docker info --format` | 按给定模板只显示需要的 Docker 字段。第一次读平台和限额能力，第二次读 Docker 镜像与卷所在的数据目录。 |
| `docker compose version` | 应打印 Compose v2 的版本号。缺少插件时先为目标机安装 Compose v2。 |
| `df -h /data` | `-h` 用易读单位显示容量。将路径换成实际数据盘、上传目录以及上一步查出的 Docker 数据目录，核对各自的 `Avail`。 |
| `ip -4 addr show`、`ss -lnt` | `-4` 只列 IPv4。对 `ss`，`-l` 表示监听，`-n` 显示数字端口，`-t` 只看 TCP。确认其他机器能访问配置的私网地址，并为同机每个监听端口留出位置。 |

<a id="unpack"></a>

### 1.2 在各机核验并解压同一版本

若下载的是 GitHub Actions 的 `offline-compose-v0.0.19-linux-amd64.zip`，先解开外层 ZIP。下面这条在放有 ZIP 的交付机执行。`-d delivery` 将内容解到 `delivery/`，其中有服务器归档 `.tar.gz`、同名校验文件 `.tar.gz.sha256` 和下载辅助脚本。将归档和校验文件一起上传到每台本次要安装的主机。若拿到的已经是归档与校验文件，直接从下一段开始。

```bash
unzip offline-compose-v0.0.19-linux-amd64.zip -d delivery
```

若使用正式 GitHub Release 的分片发布，交付方可先在联网机设置 `TAG=v0.0.19`（按实际版本替换），再运行该 Release 的 `bash fetch-bundle.sh --tag "$TAG" --output ./delivery`。`--tag` 选择与下载器配套的完整发布标签，`--output` 指定生成整包和校验文件的目录。离线目标机只需接收这两个文件。

在 **每台目标机可写的文件交接目录**打开 Bash，执行下面一段。每次建一个新的解包目录，避免同版本候选包混入上次填写的配置。`TAG` 取实际文件名中 `moss-server-` 与 `-linux-amd64` 之间的全部字符。例如版本为 0.0.19 的包用 `v0.0.19`，收到 `moss-server-v0.0.16-offline.3-linux-amd64.tar.gz` 则用 `v0.0.16-offline.3`。

```bash
set -e
TAG=v0.0.19
BUNDLE="moss-server-${TAG}-linux-amd64"
sha256sum -c "${BUNDLE}.tar.gz.sha256"
STAGING=$(mktemp -d "$PWD/moss-delivery-XXXXXXXX")
tar -xzf "${BUNDLE}.tar.gz" -C "$STAGING"
cd "$STAGING/$BUNDLE"
cat VERSION images.tsv
```

| 命令 | 参数与预期结果 |
| --- | --- |
| `set -e`、`TAG=…`、`BUNDLE=…` | 在这段 Bash 操作中，校验等命令失败时停止。`TAG` 保存发行标签，`BUNDLE` 拼出文件名前缀及解包目录名。 |
| `sha256sum -c` | 按文件内的摘要与归档名核验内容。应打印归档名和 `OK`。校验文件的来源或摘要应通过可信交付渠道核对。 |
| `tar -xzf`、`cd` | `-x` 解包，`-z` 解 gzip，`-f` 指定归档。解包后进入同名目录，应能看到 `deploy.sh`、`init.sh`、`images/`、`compose/`、`config/` 和手册。 |
| `cat VERSION images.tsv` | 第一项是本包版本，其后四行依次按列显示镜像种类、Docker 引用和配置文件 SHA-256。镜像存储方式不同，本地镜像 ID 可能不同。 |

同一版本号可能有多个分支候选包。交接时同时记录 Actions 运行号、提交和本次整包摘要。同一安装目录已装同版本但包内清单不同时，安装器会停止。平行验收使用独立的站点 ID、安装目录、数据、端口和数据库。

### 1.3 在 A 填写站点配置，选择单机或多机

在 **A 的解包目录**按[配置文件的读取顺序](#site-config)准备 `config/site.env`。以下示例给出可替换地址的完整配置。

**可直接改地址的单机 HTTP 配置。** 假定 A 的私网地址为 `192.168.10.10`，数据盘挂在 `/data`。把下面整段作为 `config/site.env`，逐处换成客户现场的值。配置文件每行一个键，`WORKERS` 的完整 JSON 放在同一行。

```dotenv
SITE_ID=office
DATA_ROOT=
PUBLIC_URL=http://192.168.10.10:8080
CONTROL_URL=http://192.168.10.10:8091
EDGE_IP=192.168.10.10
PG_ENDPOINT=192.168.10.10:5432
IM_ENDPOINT=192.168.10.10:8090
WEB_ENDPOINT=192.168.10.10:18080
CONTROL_ENDPOINT=192.168.10.10:18081
WORKERS='[{"id":"worker-a","ip":"192.168.10.10","port":18088,"sandbox_slots":2,"tasks_per_sandbox":1,"sandbox_memory":"256m"}]'
```

**多机首装**使用同一份配置，将上面的 `WORKERS` 行替换为下面一行，再开始 A 的安装。有更多执行机时，在这行中继续追加各自的对象。A 会一次为清单内每个节点签发材料。

```dotenv
WORKERS='[{"id":"worker-a","ip":"192.168.10.10","port":18088,"sandbox_slots":2,"tasks_per_sandbox":1,"sandbox_memory":"256m"},{"id":"worker-b","ip":"192.168.10.11","port":18088,"sandbox_slots":2,"tasks_per_sandbox":1,"sandbox_memory":"256m"}]'
```

| 配置 | 本例如何填写及核对 |
| --- | --- |
| `SITE_ID`、`DATA_ROOT` | 全站使用同一站点 ID。`DATA_ROOT=` 留空时解析为各机安装目录下的 `data/`，默认 `/data/moss-server/data`。自定义数据盘填写专用绝对路径，新站从空目录开始。 |
| `PUBLIC_URL`、`CONTROL_URL`、`EDGE_IP` | PUBLIC_URL 供员工登录，CONTROL_URL 供 Worker 注册，两者都到 A 的 `EDGE_IP`，分别使用 8080、8091。B 必须能访问 A 的节点入口。 |
| `PG_ENDPOINT`、`IM_ENDPOINT` | 填应用和执行机可达的私网 IP 和端口。自部署 PG 和通信服务在本例分别发布为 `5432:5432`、`8090:8090`。客户提供的 PG 由 DBA 管理监听和访问范围。 |
| `WEB_ENDPOINT`、`CONTROL_ENDPOINT` | 填 Edge 能访问的私网 IPv4 和端口。本例生成 `18080:8088`（Web）和 `18081:8088`（Control）。Web 通过完整的 `CONTROL_ENDPOINT` 访问 Control。 |
| `WORKERS` | `id` 对应部署参数和节点包名，`ip` 是节点本机私网地址，`port` 是 Web 必须能访问的监听端口。每项配置 `sandbox_slots`、`tasks_per_sandbox` 和 `sandbox_memory`，执行任务容量为两者乘积，沙箱总内存为沙箱槽位乘以单沙箱内存。旧 `slots` 配置仍按沙箱槽位兼容读取。相同端口可用于不同主机。 |

样例使用 HTTP，可以直接进行 1.4。使用 HTTPS 的站点先完成下方证书配置。配置字段的完整格式和可选项见[架构说明](架构说明.md#站点配置与网络方向)。

每个 Worker 的任务上限为 `sandbox_slots × tasks_per_sandbox`。例如 2 个沙箱、每箱 2 个并发任务允许同时执行 4 个任务，同一专家最多并行 2 个不同会话，同一会话仍按顺序执行。全站将各节点任务上限相加，沙箱内存预算按各节点的 `sandbox_slots × sandbox_memory` 求和。首装、重跑、升级和扩容会核对这些上限，已有模型并发和排队设置保留。

默认每个主沙箱共享 1 核 CPU 配额，进程和线程合计最多 128 个。可在指定 Worker 的 JSON 对象内单独加 `"sandbox_cpus":1.5` 或 `"sandbox_pids_limit":256`，也可同时添加。省略或移除某一项时该项使用默认值。Docker 对每个沙箱独立实施限制，不改变 Worker 主容器的资源设置。已安装的节点须按[调整 Worker 资源](#worker-resources)重新签发。

#### 使用 HTTPS 时准备证书

Web、Control、通信和自部署 PG 的 Docker 映射均为 `宿主端口:容器端口`，发布范围遵循 Docker 宿主机的默认设置。Edge 和 Worker 用宿主机网络，在本机全部 IPv4 接口监听配置的端口。同一台机器上的角色必须使用不同端口。请按调用方限制端口的入站网段，尤其是数据库、Control 和 Worker。跨机通信、Edge 转发和 Worker 来源校验继续使用配置中的实际地址。

员工和 Control 入口可独立选 HTTP 或 HTTPS。受控内网可设 `PUBLIC_URL=http://192.168.10.10:8080`、`CONTROL_URL=http://192.168.10.10:8091`，两个入口均无需证书。HTTP 明文传输凭据。Control 使用 HTTP 域名时，Worker 固定连接已签发的 `EDGE_IP` 并保留 URL 的 Host。

每个 HTTPS 入口都要在 Edge 机安装对应的证书链和私钥。先运行 `sudo install -d -m 0700 /data/moss-server/tls`，再用 `sudo install -m 0600` 将文件安装为 `public-cert.pem`、`public-key.pem` 或 `control-cert.pem`、`control-key.pem`。证书 SAN 应匹配 URL 的域名或 IP。Control 使用内部 CA 时，签发前还要在**签发机**的同一目录放入 `control-ca.pem`，Worker 从自己的签名材料取得 CA。员工设备需信任员工入口的证书链。

例如仅员工入口使用 HTTPS 时，把 `PUBLIC_URL` 改为 `https://employees.example.com`，在 Edge 的私网 IP 预留 443，保留原 `CONTROL_URL`。在 Edge 机执行以下示例，源文件名换成证书交付方提供的文件。

```bash
sudo install -d -m 0700 /data/moss-server/tls
sudo install -m 0600 employees-fullchain.pem /data/moss-server/tls/public-cert.pem
sudo install -m 0600 employees-key.pem /data/moss-server/tls/public-key.pem
```

`install -d` 创建目录，`-m 0700` 允许属主进入和读写目录，`-m 0600` 使文件仅属主可读写。若节点入口也选 HTTPS，例如 `https://control.example.com:8091`，在首次签发和部署前，按下例把对应文件放到 A。内网 CA 颁发时额外执行最后一行，提供 CA 公共证书链，CA 私钥由颁发机构保管。

```bash
sudo install -d -m 0700 /data/moss-server/tls
sudo install -m 0600 control-fullchain.pem /data/moss-server/tls/control-cert.pem
sudo install -m 0600 control-key.pem /data/moss-server/tls/control-key.pem
# 仅在节点入口使用内部 CA 时执行
sudo install -m 0600 internal-ca.pem /data/moss-server/tls/control-ca.pem
```

### 1.4 在 A 启动整套服务

在 **A 的解包目录**执行以下命令。部署前核对 `config/site.env`，首次运行会将它安装为 `/data/moss-server/.env`，后续操作读取这份持久配置。

```bash
ROOT=${ROOT:-/data/moss-server}
sudo ./deploy.sh --install-dir "$ROOT" --role all-in-one --node worker-a
sudo "$ROOT/status.sh"
```

| 命令或参数 | 作用和预期结果 |
| --- | --- |
| `sudo ./deploy.sh` | 用管理员权限运行解包目录的安装器。它校验并加载本机镜像，生成 Compose 配置，启动 PG，运行两库迁移，初始化站点并依次启动服务。 |
| `--role all-in-one --node worker-a` | 选择 A 的六个常驻服务，并从 `WORKERS` 中选定本机执行节点。成功时输出 `Ready: all-in-one worker-a`。 |
| `/data/moss-server/status.sh` | 用已安装版本列出 A 的容器，并向本机 Control 查询全站节点。此时应看到 A 的六个常驻服务和就绪的 `worker-a`。其他预配节点将在各自启动后就绪。 |

**单机首装**接下来执行 1.6。**多机首装**继续 1.5。在 A 检查 B 的专属材料已经生成，并通过独立可信渠道将指纹值交给 B 的运维人员。

```bash
sudo ls -l /data/moss-server/enrollment/outbox/worker-b.tar
sudo cat /data/moss-server/site.fingerprint
```

`ls -l` 显示包的权限、大小和文件名，`cat` 打印站点公钥指纹。此时可直接分发凭据，跳过 `add-worker`。

<a id="worker-install"></a>

### 1.5 多机首装时交付凭据并启动各 Worker

B 先按 1.1、1.2 检查主机并进入解包目录。下表列的是公共离线包之外还要交接的三个文件。将下列操作逐台应用到其他执行机时，把 SSH 目的地址和所有 `worker-b` 替换为该机配置的地址和节点 ID。

| 文件 | 从 A 取得 | 安装到 B |
| --- | --- | --- |
| 站点配置 | `/data/moss-server/.env` | 解包目录的 `config/site.env`，首次安装时脚本复制到 `/data/moss-server/.env`。 |
| 站点指纹 | `/data/moss-server/site.fingerprint` | `/data/moss-server/site.fingerprint` |
| B 的签名凭据包，保留 tar 原样 | `/data/moss-server/enrollment/outbox/worker-b.tar` | `/data/moss-server/enrollment/inbox/worker-b.tar` |

**在 A 发送文件。** 以下命令在 **A** 的 Bash 中执行，假定 B 上的接收账号为 `ops`，已允许 SSH 登录并核实主机身份。替换为现场账号和 B 地址。

```bash
set -o pipefail
sudo tar -C /data/moss-server -cf - .env site.fingerprint enrollment/outbox/worker-b.tar |
  ssh -T ops@192.168.10.11 'set -e; umask 077; install -d -m 0700 "$HOME/moss-enrollment"; tar -xf - -C "$HOME/moss-enrollment"'
```

`-C /data/moss-server` 让 tar 从该目录读取三个相对路径，`-c` 创建归档，`-f -` 把归档写到标准输出。管道把内容直接送入 SSH。`ssh -T` 禁用伪终端，保留二进制数据。`set -o pipefail` 使任一侧失败都会反映在命令结果里。接收端 `set -e` 遇错退出，`umask 077` 限制新建文件权限，`install -d -m 0700` 创建账号独占目录，`tar -xf - -C` 从标准输入解包到指定目录。成功时命令退出码为 0，B 的交接目录中有配置、指纹及 `enrollment/outbox/worker-b.tar`。使用受保护介质时交付相同三项，保留相对路径。站点签发私钥留在 A。

**在 B 安装文件并启动 Worker。** 登录 **B**，在刚解压的版本目录执行。先按独立可信渠道从 A 运维取得指纹值，运行前两行核对，匹配后再安装材料。

```bash
HANDOFF="$HOME/moss-enrollment"
cat "$HANDOFF/site.fingerprint"
```

```bash
install -m 0600 "$HANDOFF/.env" config/site.env
# 将 DATA_ROOT 改为 B 的专用数据路径，或填 DATA_ROOT= 以使用 B 安装根下的 data/
vi config/site.env
ROOT=${ROOT:-/data/moss-server}
sudo install -d -m 0700 "$ROOT" "$ROOT/enrollment/inbox"
sudo install -m 0600 "$HANDOFF/site.fingerprint" "$ROOT/site.fingerprint"
sudo install -m 0600 "$HANDOFF/enrollment/outbox/worker-b.tar" "$ROOT/enrollment/inbox/worker-b.tar"
sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role worker --node worker-b
```

`install -d -m 0700` 创建仅管理员可访问的目录，`install -m 0600` 限制文件读取。核对 B 的数据路径后，将指纹和专属节点材料放到 B 的持久安装目录。`--role worker` 仅安装执行服务，`--node worker-b` 对应站点配置中的 ID 和同名签名包。安装器加载应用镜像，校验节点身份和依赖，启动本机 Worker 并等待 Control 租约生效。成功标志是 `Ready: worker worker-b`。重试时保持原节点 ID、原数据盘和原节点材料。

<a id="verify-nodes"></a>

### 1.6 核对节点就绪并从员工端验收

**单机**在 A 执行以下命令。`check` 检查所选角色的监听和依赖，`--node` 指向本机 Worker。两条检查应分别以 `Checks passed` 结束。多机首装请等各远端 Worker 启动后再检查 Web，它会探测配置内的全部节点。

```bash
sudo /data/moss-server/deploy.sh check --role worker --node worker-a
sudo /data/moss-server/deploy.sh check --role web
```

**多机**逐台检查远端 Worker，最后在 A 检查全站。

在 **B** 检查本节点。使用 `current` 表示检查已经安装并启用的版本。

```bash
sudo /data/moss-server/deploy.sh check --role worker --node worker-b
```

`check` 检查本机配置和依赖，`--role worker --node worker-b` 选择 B 的监听地址、运行代次、卷及连接目标。现场应看到到 PG、IM、Control 的连接检查通过，末行含 `Checks passed`。该命令也可用于排障。确认已注册且可接任务，还要看 A 上的租约和业务结果。

在 **A** 检查 Web 能看到新节点，然后从 Control 查询实际节点状态。

```bash
sudo /data/moss-server/deploy.sh check --role web
sudo /data/moss-server/status.sh
```

第一条从 Web 的网络环境探测 PG、IM、Control 及当前配置里的每个 Worker，核对 `web WORKERS.worker-b` 显示 `OK` 并以 `Checks passed` 收尾。第二条先列出 A 的 Compose 容器，再由 Control 返回全站节点。应看到 `worker-a`、`worker-b` 两行均为 `ready`。在 B 上运行同一条 `status` 只能列出 B 的本地容器。

在 A 的受控终端用 `sudo less /data/moss-server/initial-admin` 读取首次管理员凭据，按 `q` 退出。用浏览器或客户端打开配置的 `PUBLIC_URL`（本例为 `http://192.168.10.10:8080`），首次登录后修改密码。按[员工任务验收](#用员工账号验收首笔任务)配置模型、创建专家、发送任务并读回工作区文件。记录任务号、专家 ID 和所在节点。

<a id="expand"></a>
<a id="扩容与就绪检查"></a>

## 2. 上线后新增 Worker 节点

先看 **A 持久配置**里的 `WORKERS` 和签发目录。如果目标节点已在首次安装时配置，且对应的 `outbox/<节点ID>.tar` 已生成，直接进行 2.2。以下以原来只有 A、现需增加 B 为例。若站点已有多个节点，请保留它们的原顺序和内容，一次追加一个新节点。

### 2.1 在 A 追加配置并登记新节点

在同时承担签发和 Control 的 **A** 执行 `sudoedit /data/moss-server/.env`。用管理员权限打开持久配置，只在原有 `WORKERS` 数组末尾追加 B。原站点只有 A 时，更新后的整行如下。

```dotenv
WORKERS='[{"id":"worker-a","ip":"192.168.10.10","port":18088,"sandbox_slots":2,"tasks_per_sandbox":1,"sandbox_memory":"256m"},{"id":"worker-b","ip":"192.168.10.11","port":18088,"sandbox_slots":2,"tasks_per_sandbox":1,"sandbox_memory":"256m"}]'
```

保存后在 **A** 执行以下命令。

```bash
sudo /data/moss-server/deploy.sh add-worker --role control --node worker-b
sudo ls -l /data/moss-server/enrollment/outbox/worker-b.tar
sudo cat /data/moss-server/site.fingerprint
```

`add-worker` 将节点写入站点拓扑并签发凭据。`--role control` 使用本机控制服务，`--node worker-b` 精确选择刚追加的节点。成功标志是 `Registered worker-b`，并且第二条命令能列出新包，第三条显示可独立核对的指纹。脚本会校验并平滑重载 A 上的 Edge，已有服务可继续运行，无需重启 A。Edge 单独部署的站点按[角色拆分说明](#首装与角色拆分)在 Edge 机同步并重载。

### 2.2 将凭据交给 B，安装并检查

1. **在 B 准备环境和离线包。** 按 [1.1](#prerequisites) 检查 Docker 能力，按 [1.2](#unpack) 核验并解压与 A 相同的版本。
2. **在 A 发出三个文件，在 B 安装到位。** 按 [1.5 的路径表和复制命令](#worker-install) 交付已更新的配置、已核对的指纹、B 专属的 tar。B 的 `inbox/` 中应有 `worker-b.tar`。
3. **在 B 的解包目录启动。** 执行 `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role worker --node worker-b`。安装器选择 B 的凭据、加载应用镜像并启动本机 Worker。出现 `Ready: worker worker-b` 后，执行 `sudo /data/moss-server/deploy.sh check --role worker --node worker-b`，确认连接检查通过。
4. **在 A 验收。** 执行 `sudo /data/moss-server/deploy.sh check --role web` 验证 Web 到 B 的访问，再执行 `sudo /data/moss-server/status.sh` 查看全站租约。应同时看到 `worker-a` 和 `worker-b` 为 `ready`。
5. **用员工账号复核。** 从原专家读回扩容前写入的文件，再创建新专家、运行任务并核对实际分配节点。新专家按归属与可用容量选择节点。[员工任务验收](#用员工账号验收首笔任务)

<a id="worker-resources"></a>
### 2.3 调整 Worker 资源

以下以单独部署在 B 上的 `worker-b` 为例。先确认所有机器均已完成升级，保留原工作区卷和站点材料。

1. 在 B 执行 `sudo /data/moss-server/stop.sh`。仅当 B 只运行目标 Worker 时使用此命令。同机有其他角色时，按[恢复步骤](#中断与-worker-恢复)只排空和停止目标代次及其沙箱，再执行 `"${compose[@]}" run --rm --no-deps -T "$node" mosswork execution confirm-stop --node "$node" --incarnation "$generation"`。此时先不要重启。
2. 在签发及 Control 机 A 执行 `sudoedit /data/moss-server/.env`，只调整目标节点的资源字段。保留原 ID、IP、端口和其余节点。执行 `sudo /data/moss-server/deploy.sh configure-worker --role control --node worker-b`。脚本核实原代次的停止证明，输出 `Worker capacity` 和 `Registered worker-b` 后再分发材料。
3. 按 [1.5](#worker-install) 将更新后的配置、该节点的签名包交付 B，核对原指纹。拆分部署的 Web、Edge 若引用了新的节点配置，同步各自的配置和签名包。各机保留本机的持久数据路径。
4. 在 B 执行 `sudo /data/moss-server/deploy.sh --role worker --node worker-b`，确认新代次为 `ready`。用原专家读取已有文件，在执行机对新启动的主沙箱运行 `sudo docker inspect -f '{{.HostConfig.NanoCpus}} {{.HostConfig.PidsLimit}}' 容器ID`。默认输出为 `1000000000 128`。仅初始化容器的进程上限为 16。

如果停止证明缺失、其他节点配置有变化或现有预留超过新上限，先核对原代次和配置，再重跑同一命令。不要删除容器或工作区卷来消除提示。

## 用员工账号验收首笔任务

1. 在已能访问员工入口的电脑上，用浏览器打开 `PUBLIC_URL`。桌面客户端的“服务器地址”也填此完整 URL，保留协议和端口。员工在登录页完成滑块验证。使用内部 CA 的 HTTPS 站点，需让浏览器和原生客户端所用的系统信任库分别信任站点证书链。在两端各登录一次、发送消息，确认能逐步收到回复。
2. 管理员在模型设置中添加现场模型提供商，填写接入端点、凭据、模型 ID，启用模型并给测试员工开通该模型。用员工账号登录，选择“新建专家”，发送一个有明确预期回答的任务。确认能看到回复、重新打开会话仍可看到历史。
3. 在专家工作区新建 `deployment-check.txt`，写入本次验收的唯一标记。重新打开该文件并核对内容。记录员工、专家 ID、任务号、入口 URL 和标记。
4. 若要验收从 A 扩到 B，在扩容前用员工甲完成上述步骤，扩容后先用甲读回同一文件，再用另一名员工创建新专家。为可重复地验证 B，**新建验收站**时可将 A、B 都配置为 `sandbox_slots=1`、`tasks_per_sandbox=1`。保持甲在 A 的专家沙箱活动，在管理员“高级设置 → 执行节点”确认 A 的沙箱占用为 1/1、B 为 0/1 且就绪，随即让员工乙创建专家。生产站点按实际配置和租约选点，同一员工已有专家的节点享有优先权。

```bash
# 在 A 执行。替换 RUN_ID 为实际任务号。仅在已部署 B 时查询 worker-b。
sudo docker compose --env-file /data/moss-server/.env -p moss-office -f /data/moss-server/docker-compose.yml exec -T control mosswork execution workspaces --node worker-a
sudo docker compose --env-file /data/moss-server/.env -p moss-office -f /data/moss-server/docker-compose.yml exec -T control mosswork execution workspaces --node worker-b
sudo docker compose --env-file /data/moss-server/.env -p moss-office -f /data/moss-server/docker-compose.yml exec -T control mosswork execution list --state completed --limit 100
sudo docker compose --env-file /data/moss-server/.env -p moss-office -f /data/moss-server/docker-compose.yml exec -T control mosswork execution inspect RUN_ID
```

`-p` 选择当前站点的 Compose 项目，`-f` 选择安装器生成的配置。`exec -T control` 在已经运行的 Control 容器里执行命令。`workspaces` 列出专家、节点和工作区卷。`list` 按状态列出任务，按 `agent_id`、`thread_id` 与验收会话匹配，复制该行 `run_id` 给 `inspect`。`--state completed` 仅查成功结束的任务，`--limit 100` 每页最多取 100 条，`inspect RUN_ID` 展示该任务待核对的模型用量和工具回执。若超过一页，加 `--after 上页最后一个run_id` 继续查。如任务尚未完成，改查 `running`、`failed` 或 `unknown`。`completed`、员工端收到预期回复且能读回原文件，三项都满足才记为端到端通过。

**员工邀请与退出。** 管理员在「用户管理」中创建邀请并复制链接。用员工浏览器打开，核对协议、域名和端口与安装目录 `.env` 中的 `PUBLIC_URL` 一致。HTTPS 站点的链接应以 `https://` 开头。用这个链接完成注册，进入个人专家列表。为验证退出只影响本次登录，可在另一个浏览器单独登录同一员工账号。在第一个浏览器退出，刷新受保护页面应回到登录页；第二个浏览器仍可使用。

**双 Worker 故障验收。** 在隔离验收站，先记录测试员工的默认节点，以及一个归属另一台健康 Worker 的专家和任务号。停用该员工的默认 Worker 并等待 Control 将其标为离线，再让员工刷新个人专家列表，从列表打开健康节点上的专家，发送新任务并核对回复及实际执行节点。属于离线节点的专家仍保留原归属，访问其工作区和执行任务需等待该节点恢复。按[Worker 恢复步骤](#中断与-worker-恢复)恢复测试节点。

| 签收记录 | 运维填写 |
| --- | --- |
| 安装版本、整包 SHA-256、日期、执行人 | |
| 各主机、角色、员工入口及 Control 入口 | |
| 单机首笔任务号、专家 ID、节点、读回标记 | |
| 扩容后旧文件读回、新任务号与实际节点（如适用） | |
| 浏览器、桌面客户端及模型服务验证结果 | |

## 首装与角色拆分

本节适用于分开初始化、控制机不运行 Worker，或数据库、通信等角色使用独立主机的站点。

需要分步初始化时，首次执行 `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role all-in-one --node worker-a --defer-init`，看到 `waiting_init` 后在原解包目录执行 `sudo ./init.sh --install-dir "${ROOT:-/data/moss-server}" --role all-in-one --node worker-a`。控制面集中、Worker 分机时，控制机执行 `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role control-host`，就绪后向每个 Worker 分发材料。

分角色部署时，在唯一签发机执行 `sudo ./init.sh --install-dir "${ROOT:-/data/moss-server}" --prepare-site`。通过受保护渠道将 `/data/moss-server/enrollment/outbox/` 下对应角色或节点的 tar 交给接收机。以 worker-b 为例，在接收机的交接目录执行下列命令。先通过独立可信渠道核对 `site.fingerprint` 的内容。

```sh
sudo install -d -m 0700 /data/moss-server /data/moss-server/enrollment/inbox
sudo install -m 0600 site.fingerprint /data/moss-server/site.fingerprint
sudo install -m 0600 worker-b.tar /data/moss-server/enrollment/inbox/worker-b.tar
```

各机回到解包目录，按表中顺序操作。接收机使用自己的角色包，如 `control.tar` 或 `pg.tar`。站点签发私钥和整套 outbox 留在签发机。

把同一站点配置复制到各台新机解包目录的 `config/site.env`，其中各 `*_ENDPOINT` 填对应角色所在主机的 IP。把签发机设在 Control 机，便于以后原地增发节点。每个目标角色需要的入站文件是角色名加 `.tar`，Worker 使用节点名加 `.tar`。`--prepare-site` 生成站点身份、每个接收方的材料和指纹，输出的 `Site fingerprint` 用于后续核对。

| 顺序 | 主机 | 包内命令 |
| --- | --- | --- |
| 1 | PG | `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role pg` |
| 2 | Control | `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role control --defer-init`，随后 `sudo ./init.sh --install-dir "${ROOT:-/data/moss-server}" --role control --migrate-only` 完成两库迁移 |
| 3 | 通信 | `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role communication` |
| 4 | Control | `sudo ./init.sh --install-dir "${ROOT:-/data/moss-server}" --role control` 完成初始化并启动 Control |
| 5 | Web、Edge | 分别执行 `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role web` 和 `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role edge` |
| 6 | 各 Worker | `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role worker --node worker-b`，节点名按本机材料填写 |

`--defer-init` 在准备本机角色后返回 `waiting_init`。角色包含 PG 时会先启动并等待 PG。随后运行的 `init.sh` 复用站点配置和角色材料。`--migrate-only` 仅完成通信库与业务库迁移，之后仍要执行表中第 3、4 步。每个常驻角色应出现对应的 `Ready` 输出，再推进下一步。

例如新站只把 PG 部署到 B，其余角色都在 A，则 `PG_ENDPOINT` 使用 B 的私网地址。先在 A 签发并向 B 交付 `pg.tar`。第 1 步在 B 执行，第 2 至 6 步依次在 A 的同一个解包目录执行，Worker 的 `--node` 填 A 的节点 ID。对已上线站点迁出既有 PG，需要另行安排两库备份、停写和数据切换。

如果 Edge 单独部署，在 B 开始注册前，先在 Edge 机更新 `/data/moss-server/.env` 和 `/data/moss-server/enrollment/inbox/edge.tar`，重新执行 `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role edge`。在该机执行以下命令，让运行中的代理载入新 Worker 的来源地址。项目名按 `SITE_ID` 替换。独立 Web 机也要同步持久配置，以便其连接检查覆盖 B。

```sh
sudo docker compose --env-file /data/moss-server/.env -p moss-office -f /data/moss-server/docker-compose.yml exec -T edge nginx -t
sudo docker compose --env-file /data/moss-server/.env -p moss-office -f /data/moss-server/docker-compose.yml exec -T edge nginx -s reload
```

`exec -T edge` 在运行的 Edge 容器中执行命令。`nginx -t` 校验证书和配置文件，看到校验通过后再执行 `nginx -s reload`，让主进程平滑载入新配置。随后在 B 做节点连接检查并在 Control 查到 `ready`。

<a id="three-hosts"></a>

### 三机首装：数据库机、应用机、执行机

这个例子使用三台 Linux amd64 主机。数据库机为 `192.168.10.20`，应用机为 `192.168.10.10`，执行机为 `192.168.10.30`。每台机器都解压同一份经过 SHA-256 校验的包。下列命令从各自的解包目录执行。在三台机器的 Bash 中分别设定 `ROOT=/data/moss-server`（或各自的自定义安装目录），各机的 `data/` 属于本机。两台接收机各自核对并填写本机的 `DATA_ROOT`。

在应用机写入 `config/site.env` 并把同一份站点配置交给另外两台机器。下面的 HTTP 地址用于受控内网。HTTPS 的证书、域名和 CA 配置见第 1.3 节。

```dotenv
SITE_ID=office
DATA_ROOT=/data/moss-server/data
PUBLIC_URL=http://192.168.10.10:8080
CONTROL_URL=http://192.168.10.10:8091
EDGE_IP=192.168.10.10
PG_ENDPOINT=192.168.10.20:5432
IM_ENDPOINT=192.168.10.10:8090
WEB_ENDPOINT=192.168.10.10:18080
CONTROL_ENDPOINT=192.168.10.10:18081
WORKERS='[{"id":"worker-a","ip":"192.168.10.30","port":18088,"sandbox_slots":2,"tasks_per_sandbox":1,"sandbox_memory":"256m"}]'
```

| 顺序 | 在哪里执行 | 操作和放行条件 |
| --- | --- | --- |
| 1 | 应用机 | `sudo ./init.sh --install-dir "$ROOT" --role communication,control,web,edge --prepare-site`。保留签发私钥。用前述交接步骤把 `pg.tar` 交给数据库机，把 `worker-a.tar` 交给执行机。各接收机独立核对指纹，将角色包放到安装目录的 `enrollment/inbox/`。 |
| 2 | 数据库机 | `sudo ./deploy.sh --install-dir "$ROOT" --role pg`。看到 `Ready: pg` 后，执行 `sudo docker compose --project-directory /data/moss-server ps`，确认 `pg` 健康。 |
| 3 | 应用机 | `sudo ./deploy.sh --install-dir "$ROOT" --role communication,control,web,edge`。本次调用完成两库迁移并启动四个常驻服务。确认员工入口的 `/api/health/ready` 返回 200。 |
| 4 | 执行机 | `sudo ./deploy.sh --install-dir "$ROOT" --role worker --node worker-a`。看到 `Ready: worker worker-a` 后，在应用机执行 `sudo /data/moss-server/status.sh`，确认同一节点为 `ready`。 |
| 5 | 员工浏览器 | 从 `PUBLIC_URL` 登录，核对两个平台的下载，按[首笔任务](#用员工账号验收首笔任务)创建专家、读写文件、提交任务。用执行编号在 Control 对照实际承接节点。 |

`--role` 可接逗号分隔的角色。再次安装一个角色时，安装器读取本机 `installed.json`，将已安装角色与本次角色合并生成 YAML。运行 `sudo docker compose --project-directory /data/moss-server config --services` 可检查本机结果。应用机的常驻服务应当恰好是 `communication control web edge`，加上 `--profile bootstrap` 还会列出双库连接检查 `pg-preflight` 和两个一次性迁移作业。

<a id="external-pg"></a>

### 外部 PostgreSQL 首装

本流程在 DBA 已管理的 PostgreSQL 实例上创建新站的两个空库。固定使用 `mosswork_app` → `mosswork` 和 `im_app` → `mosswork_im`。两个库名与两个集群级角色名都须空闲。旧单体或其他站点已占用任一名称时，选择另一个实例，或按[旧单体迁移](#monolith)评估原数据。

**1. 在签发机生成交付文件。** 在包的 `config/site.env` 填好实际私网 `PG_ENDPOINT=IP:端口`、其他角色地址及 Worker 清单。在解包目录执行以下命令。示例采用默认安装目录；包内 Python 通过无网络容器读取签发机上的 `authority.json`。DBA 只领取 `bootstrap.sql`。

```bash
sudo ./init.sh --install-dir "${ROOT:-/data/moss-server}" --prepare-site --role communication,control,web,edge
sudo install -d -m 0700 /data/moss-server/dba
APP_ID=$(sudo ./compose/image-check images.tsv app)
sudo docker run --rm --pull never --network none --read-only --cap-drop ALL --user 0 \
  -v "$PWD/compose/external_pg.py:/external_pg.py:ro" \
  -v /data/moss-server/authority.json:/authority.json:ro \
  -v /data/moss-server/dba:/out \
  --entrypoint python "$APP_ID" /external_pg.py /authority.json /out/bootstrap.sql
```

助手使用本站已签发的 `db`、`im_db` 生成 SCRAM-SHA-256 校验值。成功时静默新建权限为 `0600` 的 SQL 文件；目标已存在时停止。通过站点的私密交付渠道传给 DBA，在接收端保持相同权限。签发私钥、节点令牌、明文口令留在原有签发与角色材料中。

**2. DBA 在确认的目标实例执行一次。** 使用能建库、建角色、为两位属主建库并管理这两个库授权的 DBA 账号。下例中 `DB_HOST` 为证书匹配的目标主机，`DB_PORT`、`DBA`、`CA_FILE` 和 `SQL_FILE` 分别为端口、DBA 用户、CA 文件和收到的 SQL 路径。用 DBA 的现有认证方式登录。

```bash
PGSSLMODE=verify-full PGSSLROOTCERT="$CA_FILE" psql -X -v ON_ERROR_STOP=1 \
  -h "$DB_HOST" -p "$DB_PORT" -U "$DBA" -d postgres -f "$SQL_FILE"
```

`postgres` 仅作为初始管理连接。脚本检查四个名称后创建两个暂不可登录的角色，从 `template0` 建库，只收紧两个新库及其 `public` schema 的权限，最后开放角色登录。共享 `postgres` 库及其他业务库的 PUBLIC 授权保持原样。不要加 `--single-transaction`，因为 PostgreSQL 的 `CREATE DATABASE` 必须在事务外执行。执行中断时由 DBA 核对已创建对象、属主、权限和库中内容；直接重跑会因重名而停止。

**3. DBA 放行应用节点。** 防火墙与 `pg_hba.conf`（托管服务用等价规则）仅允许实际应用来源连接各自数据库，使用 SCRAM。若共享实例的其他库沿用 PUBLIC 的 CONNECT 权限，须在普遍放行规则之前限制这两个登录角色。例如将以下网段换为 PG 实际看到的应用出口地址，并按需逐条列出。

```text
hostssl mosswork    mosswork_app  192.168.10.0/24  scram-sha-256
hostssl mosswork_im im_app        192.168.10.0/24  scram-sha-256
host    all         mosswork_app,im_app  0.0.0.0/0  reject
host    all         mosswork_app,im_app  ::/0       reject
```

按 DBA 流程核对本地 socket 认证规则及配置生效情况。上面的 `verify-full` 仅针对 DBA 的 `psql` 连接。应用侧的 `PG_ENDPOINT` 接受私网 IPv4 和端口；若现场要求所有客户端验证主机名或使用专用 CA，应先验证应用及通信镜像的连接配置与信任链。

**4. 启动所选角色。** 下面以签发机兼作应用机、Worker 单独部署为例。两库就绪后，在应用机解包目录依次执行。分机时只在 Control 机运行迁移，在各机安装对应材料并选择本机角色。

```bash
sudo ./init.sh --install-dir "${ROOT:-/data/moss-server}" --role control --migrate-only
sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role communication
sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role communication,control,web,edge
sudo /data/moss-server/status.sh
sudo docker compose --env-file /data/moss-server/.env -p moss-office \
  -f /data/moss-server/docker-compose.yml --profile bootstrap config --services
```

更换 `moss-office` 为本站项目名。上述新装应用机应有四个常驻角色和 `pg-preflight`、`im-migrate`、`initialize` 三个一次性作业，列表中应无 `pg`。Worker 按节点包部署后，从 Web 与 Worker 各执行对应的 `deploy.sh check`，核对租约、登录、员工任务和通信读写。外部 PG 由 DBA 启停与备份。在默认 `PG_MODE=issued` 下，`all-in-one`、`control-host` 会选入本地 PG；对已有包内 PG 的站点，改变选角不会迁出原库。[升级备份](#upgrade-backup)

<a id="customer-pg"></a>

### 接入客户给定的两个库

业务库保存员工账号、任务和节点状态，通信库保存同事聊天记录。客户的一台 PostgreSQL 服务器可以同时放这两个库，也可以将它们放在不同服务器上。

可将下面这段发给客户的数据库管理员（DBA）。

> 请为 mosswork 准备业务、通信两个专用空库。请分别提供服务器地址、端口、库名、账号和密码，或提供两条完整的 PostgreSQL 连接串，并标明各自用途。账号需要能创建和更新各自库里的表。如需使用贵方的数据库证书，请一并提供。密码请通过约定的私密渠道交付。

首次安装要求两库的 `public` 为空，账号默认使用 `public`，有 `USAGE`、`CREATE` 权限，后续能修改本应用创建的对象。请使用可写且支持会话级 advisory lock 的连接。运行账号无需实例管理员、建库或建角色权限。

1. **准备站点配置。** 在每台主机使用的站点配置里设置 `PG_MODE=customer` 并删除 `PG_ENDPOINT` 行。地址、端口、角色和安装目录仍按前文填写。这个模式会从 `control-host` 和 `all-in-one` 自动去掉包内 PG。显式选择 `--role pg` 会报错。
2. **在唯一签发机录入连接。** 在解包目录执行以下命令。将 `ROOT` 改为实际安装目录。旧路径布局中，私密文件应放在签发机持久 `.env` 所在的实际站点目录。每个库独立选择分字段或 `url` 形式。分字段密码按原文填写，JSON 转义遵循 JSON 规则。URL 内用户名、密码、库名中的特殊字符应百分号编码，例如 `@` 写作 `%40`。每条 URL 指向一个主机和一个数据库。

```bash
ROOT=/data/moss-server
sudo install -d -m 0700 "$ROOT"
sudo install -m 0600 config/customer-pg.json.example "$ROOT/customer-pg.json"
sudoedit "$ROOT/customer-pg.json"
```

**实际填写示例**（默认位置为签发机的 `/data/moss-server/customer-pg.json`）。示例中，客户给了业务库的五项信息，运维逐项填在 `business` 中。通信库拿到的是一整条连接串，填在 `communication.url` 中。两个库也可以都逐项填，或都填连接串。

```json
{
  "business": {
    "host": "pg-app.customer.example",
    "port": 5432,
    "database": "assistant_data",
    "user": "assistant_owner",
    "password": "REPLACE_WITH_CUSTOMER_PASSWORD",
    "sslmode": "verify-full"
  },
  "communication": {
    "url": "postgresql://chat_owner:REPLACE_WITH_ENCODED_PASSWORD@pg-chat.customer.example:5433/chat_data?sslmode=verify-full"
  }
}
```

`host` 是数据库服务器地址，`port` 是端口，`database` 是要进入的库名，`user` 和 `password` 是该库的账号和密码。将示例里的地址、库名、账号和密码占位符替换成客户给的值。如果两个库在同一服务器的同一端口，两处填写相同的地址和端口，各自使用对应的库名与凭据。`sslmode=verify-full` 表示连接时核对服务器证书和主机名，证书放置见下一步。

3. **配置数据库 TLS。** 推荐两个连接都用 `sslmode=verify-full`，主机名与服务端证书 SAN 匹配。使用内部 CA 或客户提供 CA 文件时，在签发机安装相应的 PEM 公共证书链，业务库放 `$ROOT/pg-ca/business.pem`，通信库放 `$ROOT/pg-ca/communication.pem`。两库共用 CA 时将同一份证书分别安装到这两个路径。签发时会将证书随相应角色交付，生成连接指向容器内证书路径。使用系统 CA 的 PostgreSQL URL 可显式填写 `sslmode=verify-full&sslrootcert=system`，需两个运行镜像都信任该 CA。DBA 放行业务库来自 Web、Control 和各 Worker 的连接，通信库放行 Control 迁移作业和通信服务的连接。
4. **签发、检查并启动。** 以下以应用机兼任签发机、Worker 独立为例。在应用机的解包目录执行以下命令。

```bash
sudo ./init.sh --install-dir "$ROOT" --role control-host --prepare-site
sudo ./deploy.sh check --install-dir "$ROOT" --role control
sudo ./deploy.sh --install-dir "$ROOT" --role control-host
```

`check --role control` 从 Control 的容器网络用两套账号做只读检查。部署时 `pg-preflight` 再次核对两库，记录本站签发指纹与数据库用途，随后 `im-migrate`、`initialize` 各迁移自己的库。两条连接指到同库、权限不足、库已有其他站点的数据或证书不符时，先按业务库或通信库的报错核对。部署后请保留 Control 站点目录的 `customer-pg.bound`。分机部署时先在 Control 机完成检查及迁移，再启动通信、Control、Web 和 Edge，见[首装与角色拆分](#首装与角色拆分)。

5. **部署 Worker 并验收。** 按前文交接站点 `.env`、指纹与该 Worker 的签名包。在执行机运行 `sudo ./deploy.sh --install-dir "$ROOT" --role worker --node worker-b`，将节点名改为实际值。按第 1 节复验员工登录、任务完成和通信读写。扩容沿用 `add-worker`。常驻 Web、Control、Worker 只取得业务连接，通信服务只取得通信连接，Edge 无数据库凭据。完整 `customer-pg.json` 留在签发机，随签发状态私密备份。

重启、重跑和升级都沿用客户凭据。DBA 轮换同一目标库的密码时，应在维护窗口停写并停止相关角色，更新签发机私密文件，重新运行 `--prepare-site`，交接更新的签名包，再按原顺序启动。已有站点切换数据库模式或更换实例、库名时，需要另行停写、备份、恢复与验收。备份业务库与通信库时分别使用客户给定的主机、端口和实际库名，并保留两库的站点绑定记录。

## 员工邀请和团队放置

管理员在用户管理中创建邀请。员工从站点公开的 HTTPS 地址打开邀请并注册。多角色站点会在业务库登记一次默认专家创建请求。即使 Worker 暂时离线，员工也能完成注册。待有可用容量的 Worker 上线后，刷新个人专家列表即可看到默认助手。仅可使用分配专家的账号继续按管理员的授权显示专家。已有专家的账号保留现有列表。

员工可以在个人列表中看到不同 Worker 上的专家。创建团队时，选择位于同一 Worker 的成员，系统会把主持人建在这台 Worker。修改成员时，新增成员也须与主持人同节点。出现“团队主持人和成员须位于同一 Worker”时，先在工作区放置清单核对专家所属节点，再调整所选成员。迁移已有团队工作区时，须将主持人和仍要派工的成员安排在同一目标节点。站点目录在某台 Worker 下线时仍可读取。团队运行、成员修改和工作区访问需要其所属 Worker 在线。

## 在管理界面备份业务库

1. 以具备备份权限的账号进入“设置 → 备份与恢复”，打开自动备份，选择时间、保留份数以及是否包含配置和聊天记录。点击保存，等待页面显示计划已调度。
2. 点击“立即运行”，在列表中找到来源为 Control 的归档，下载并复制到另一块可靠存储。定时与立即执行共用相同选项。离线多角色安装的文件位于应用机的 `DATA_ROOT/control/app/backups/`。单体安装仍按原应用目录保存。历史 Worker 归档继续由原 Worker 提供。
3. 始终备份业务库。勾选聊天会额外纳入业务库中的会话、任务输入、事件、检查点和存放在该业务库的专家记忆；勾选配置会纳入 Control 的配置文件。保存归档的账号应有权保管其中的数据和连接信息。备份页面显示正在创建、导出或恢复时，等待当前操作结束再启动下一项。
4. 整站回退还需要相同停写时点的通信库、通信媒体、各 Worker 的专家目录和 Docker 工作区卷，以及签发材料。Control 归档先下载，再由运维在停写环境中按“多角色升级前的备份与回退”配套还原。关闭聊天选项的归档无法用来找回已经丢失的聊天。更换 Control 主机时，同步迁移其归档目录。

可在隔离恢复机上用以下命令核验下载的归档。先让 DBA 新建空的演练业务库，并将该库的安全连接信息设为 `DRILL_DB`。使用与归档兼容的 PostgreSQL 客户端。验证后再与同一恢复点的其他备份配套还原。

```bash
set -e
umask 077
drill=$(mktemp -d)
tar -xOzf "$ARCHIVE" manifest.json
tar -xOzf "$ARCHIVE" db/mosswork.dump > "$drill/mosswork.dump"
pg_restore --exit-on-error --single-transaction --no-owner --dbname="${DRILL_DB:?}" "$drill/mosswork.dump"
```

## 中断与 Worker 恢复

普通安装中断后，修复日志中指出的地址、端口或依赖，用原角色、节点和同一版本重跑。提示站点指纹不符、数据库身份不符或原卷缺失时，先核对数据盘挂载，恢复相互匹配的站点目录、数据库和工作区卷。保留原容器、安装记录、凭据和代次文件供安装器核验。

| 现场现象 | 下一步 |
| --- | --- |
| 归档校验失败 | 从交付源重新取得同版本文件和可信摘要，核验通过后再解压。 |
| 某个 IP 或端口不能绑定 | 在报错的主机运行 `ip -4 addr show`、`sudo ss -lntp`、`sudo docker ps --format '{{.Names}} {{.Ports}}'`。确认本机 IP、端口占用者及持久配置。 |
| 镜像标签冲突或磁盘不足 | 根据报错核对镜像 ID、Docker 数据盘和业务数据盘的可用空间。保留其他 Compose 项目的镜像和数据。 |
| Worker 注册失败或 TLS 校验失败 | 在执行机检查所用节点包、指纹、配置及到 Control 的网络。在 Edge 检查 Worker 来源 IP、证书 SAN 和有效期。内部 CA 核对签发机的 `control-ca.pem`。 |
| 任务无法完成、节点仍为 ready | 先核对员工的模型授权与 Worker 到模型端点的可达性，再按任务号运行 `execution inspect`，结合该节点容器日志排查。 |

主机重启后，控制面容器遵循 `unless-stopped` 重启策略。Worker 配置为 `restart: "no"`，需要在原 Worker 机核对旧代次后再启动。专家工作区默认保存在其所属 Worker 的原卷。加入另一台 Worker 可以接收新专家。原机永久损坏时，保留原归属记录，按站点备份恢复数据和身份，再单独处理需要迁移的专家。

出现 `recovery_required` 时，在**原 Worker 主机**使用本机 Compose 项目。下例使用 Bash，站点为 office，节点为 worker-b。先查询节点，复制该节点数据库记录中完整的 `incarnation`，包括冒号后的各段。

```bash
node=worker-b
compose=(sudo docker compose --env-file /data/moss-server/.env -p moss-office -f /data/moss-server/docker-compose.yml)
"${compose[@]}" run --rm --no-deps -T "$node" mosswork execution nodes
read -r -p '粘贴该节点完整 incarnation: ' generation
```

`node` 是本机节点 ID，Bash 数组 `compose` 保存本机 Compose 命令及公共参数。`read -r -p` 显示提示并将输入原样读入 `generation`。

若旧 Worker 仍在运行，先停止领取新任务，等在途任务结束后再停止该 Worker。列出该代次的沙箱及初始化容器，逐个核对，使用 `sudo docker stop 容器ID` 停止仍在运行的对应容器，保留容器及其卷。

```bash
"${compose[@]}" run --rm --no-deps -T "$node" mosswork execution drain --node "$node" --incarnation "$generation"
for state in running cancel_requested awaiting_approval unknown; do
  "${compose[@]}" run --rm --no-deps -T "$node" mosswork execution list --state "$state" --limit 500
done
# 核对以上各状态的所有页后，再单独运行以下停机命令
```

`drain` 会停止该代次领取新任务。按相同的 `node_id` 和 `incarnation` 核对各页。到达 500 条时按上节方法继续翻页。等待运行中及正在取消的任务结束，待批准和结果未知的任务按任务号逐项确认后再安排停机。

```bash
"${compose[@]}" stop "$node"
sudo docker ps -a --no-trunc --filter "label=org.mosswork.node=$node" --filter "label=org.mosswork.incarnation=$generation"
```

`stop "$node"` 停止所选 Worker 并保留容器。`--no-trunc` 打印完整容器 ID，两个标签同时匹配可定位该代次的子容器。`--incarnation` 始终取 Control 中该节点的完整旧代次。

从本次要运行的版本包目录执行恢复命令。脚本调用 `confirm-stop` 核对旧 Worker 与子容器的 Docker 停止证据，通过后再替换代次、启动并检查就绪。若原容器缺失或证据不符，保留现状并核对原机备份。对于状态为 `unknown` 的任务，在同一 Compose 环境执行 `mosswork execution inspect RUN_ID`，按原操作号核对外部结果。

```bash
sudo ./deploy.sh recover-worker --install-dir "${ROOT:-/data/moss-server}" --node "$node" --incarnation "$generation"
sudo ./deploy.sh check --install-dir "${ROOT:-/data/moss-server}" --role worker --node "$node"
```

恢复成功应看到 `Ready: worker worker-b` 和 `Checks passed`，再到 A 查询该节点的新代次与 `ready` 状态，读回原专家文件。

<a id="upgrade-backup"></a>

## 多角色升级前的备份与回退

升级命令见[维护窗口操作](#site-upgrade)。先记录两版包的 SHA-256、各机角色、镜像 ID、站点指纹、PG 位置和各 Worker 的节点、代次与卷名。关闭员工入口，暂停定时任务、IM 及外部系统写入，按[Worker 排空步骤](#中断与-worker-恢复)处理在途和结果未知的任务。保持节点间网络及 PG 可用。**无需先执行 `stop.sh`**，整机停止可能会同时关闭升级所需的 PG。

各机默认将备份写到站点目录下的 `upgrade-backups/<批次>/`。批次编号由 `auto-` 加新包 `SHA256SUMS` 文件的 SHA-256 摘要组成。提前为各机文件和 Control 上的数据库备份预留空间。备份包含密钥与业务数据，应限制访问并另存到独立介质。

| 对象 | 谁备份、验什么 |
| --- | --- |
| 包内 PG（同机或独立 `--role pg`） | Control 在停写后自动导出并校验业务库和通信库，写入 Control 主机的 `databases/app.dump`、`databases/im.dump`，同时保存清单和摘要。另存 PG 主版本、库属主、角色和授权。逻辑备份不含 PGDATA。原地恢复需沿用原集群标识，不可用全新初始化的 PGDATA 替换。 |
| 客户提供的外部 PG（`PG_MODE=customer`） | 升级工具核对数据库绑定与迁移权限，跳过两库导出。请 DBA 在升级前确认同一停写窗口内的恢复点，覆盖业务库、通信库、角色与授权，并保持主库在线。外部数据库服务器无需运行升级命令。 |
| 各主机文件 | 本机自动生成 `files/site.tar.gz`（配置、凭据、TLS、安装记录和停止凭证）、`files/data.tar.gz`（角色目录、媒体和 Worker 代次等）及 `files/volume-<卷名>.tar.gz`（本机工作区）。保留 `volumes.tsv` 和 `files/SHA256SUMS`。已有的系统备份另行保存。若 Worker 已轮换，另存代次交接文件和原容器检查记录。 |
| 对象存储和自定义挂载 | 另存外部存储和自定义挂载的恢复点。使用 S3 时核对升级环境是否已接入原桶。若生成了引用对象归档 `source-objects.tar.gz`，包内 PG 站点存于 `databases/`，客户供库站点存于 `objects/`。 |
| 交付和验证 | 在数据根以外保存两版包、备份清单和摘要，保护其中的私钥和口令。用原员工、原专家、原消息或附件和指定工作区文件的摘要建立升级前基线。 |

如需独立制作两库逻辑备份，可在停写、PG 在线时使用下例。包内 PG 正常升级无需手动执行。`BACKUP_PARENT` 指向数据根以外、备份账号可写的私有目录。DBA 在外部 PG 的备份机设置 `DB_HOST`、`DB_PORT`、`DBA` 和 TLS 信任，按实际库名和各自的连接地址调整命令。包内 PG 可在 PG 主机使用注释中的 `dump` 命令替换外部命令。

```bash
set -e
umask 077
snapshot=$(mktemp -d "$BACKUP_PARENT/moss-pg.XXXXXXXX")
dump=(pg_dump -h "$DB_HOST" -p "$DB_PORT" -U "$DBA")
# 包内 PG 改用此行，按实际 SITE_ID 替换项目名
# dump=(sudo docker compose --env-file /data/moss-server/.env -p moss-office -f /data/moss-server/docker-compose.yml exec -T pg pg_dump -U mosswork_bootstrap)
for db in mosswork mosswork_im; do
  "${dump[@]}" -Fc "$db" > "$snapshot/$db.dump"
done
(cd "$snapshot" && sha256sum mosswork.dump mosswork_im.dump > SHA256SUMS)
```

回退时先停写，保留失败日志、已执行的迁移步骤和新增数据。在隔离环境核对 `files/SHA256SUMS` 和数据库备份清单，用旧版本与同一批次恢复双库及对象、站点目录、`DATA_ROOT` 和工作区卷，保留文件属主、权限和卷标签。外部 PG 由 DBA 恢复至配套时间点。用原账号验证旧会话、附件、专家、工作区文件与新任务，确认增量数据处理完毕后再恢复流量。只切换 `current` 或镜像标签无法撤销数据迁移。

### 多 Worker 站点逐节点交付插件

插件管理员在管理页打开“插件”，查看每台节点上一次上报的插件集 SHA-256、各插件版本、启用与加载状态。节点离线时可查最后一次上报，节点换代后需等待该代重新上报。员工侧的通用插件目录只显示在线节点均已上报且文件摘要相同的插件。多 Worker 站点由运维在维护窗口逐台安装。先盘点原有单节点插件及启用状态，再将相同集合交给每台 Worker；从完整清单中移除插件即为下次启动卸载。

1. 在交付机准备 `input/plugins/<插件ID>/plugin.yaml` 和相应目录中的完整代码。包内 `plugin-catalog/CATALOG.md` 列出插件 ID、版本、文件摘要和依赖。`plugin-catalog/plugins/` 提供对应源码。只复制需要启用或保留的插件。镜像未内置的依赖，将 Linux amd64、镜像 Python 版本匹配的全部 wheel（含传递依赖）放入 `input/wheels/`。
2. 在同版应用镜像或安装了同版 mosswork 的交付机执行 `mosswork plugin pack-set input worker-plugins`。需要保留但禁用某插件时加 `--disable 插件ID`。记录命令输出的 SHA-256，通过独立可信渠道核对。将整个 `worker-plugins/` 目录发给各执行机。
3. 在各执行机设置 `ROOT=/data/moss-server`、`NODE=worker-a`（换成当地实际值）、`SET=/srv/delivery/worker-plugins`、`DIGEST=已核对的64位摘要`。按维护流程排空并停止本机 Worker，保留停止证明。然后执行下列命令。插件清单、依赖与试加载均成功后，才选择新集合。恢复本机原有角色的启动顺序；同机还有应用角色时先恢复相应的服务。

```bash
sudo docker compose --project-directory "$ROOT" run --rm --no-deps -T \
  -v "$SET:/run/plugin-set:ro" "$NODE" mosswork plugin apply-set /run/plugin-set --sha256 "$DIGEST"
sudo "$ROOT/deploy.sh" --install-dir "$ROOT" --role worker --node "$NODE"
```

4. 在管理页刷新，核对每台 Worker 的集合摘要、实际插件摘要和加载结果，再让每个节点上的专家调用该插件。旧集合保存于节点应用目录的 `plugin-releases/`；需要回退时，使用上一份已核验的交付目录及其摘要，重复应用和启动步骤。已采用集合的单 Worker 站点也沿用此流程。

<a id="site-upgrade"></a>

### 在维护窗口内升级三台主机

升级后，自部署 PG、通信、Control 和 Web 都按端口发布，Edge 和 Worker 在宿主机所有 IPv4 接口监听。请在各机核对其他网卡上的同端口占用和入站规则。员工继续使用 `PUBLIC_URL` 登录。用 `sudo docker compose --project-directory /data/moss-server port web 8088` 查看 Web 的实际映射，自定义安装时替换目录。用 `sudo ss -lntp` 核对 Edge 和 Worker 的监听。

先把同批新包交给每台主机，按[核验和解压命令](#unpack)操作。**从已核验的新包解压目录执行下列命令**。保留原安装目录、配置、站点密钥、节点名和卷。原安装使用 `install-moss-server.sh` 的单体站点沿用其 `--upgrade` 入口。多角色包的 `all-in-one` 适用本节，在本机只执行一次。

默认安装目录为 `/data/moss-server`。自定义目录在每条脚本命令后加 `--install-dir 原绝对路径`。历史多角色布局使用 `--install-dir /opt/moss-server`，沿用 `/etc/mosswork/site.env` 和原 `installed.json`。使用自定义分离目录时，保留原 `MOSS_SITE_DIR` 和 `MOSS_RELEASE_DIR`。

**数据库备份责任。** 包内 PG 由升级器备份。客户提供的外部 PG 包括 `PG_MODE=customer` 和沿用 `PG_MODE=issued`、由 DBA 使用旧版 `bootstrap.sql` 建库的站点。升级器核验两库的身份、属主和权限，确认外部部署后跳过两库导出和 PG 启停。DBA 应在升级前确认两库有一致的可恢复时间点。旧库权限与原脚本不一致时先核对部署记录，不要自行改写 `PG_MODE`。

1. 在各机执行 `sudo bash ./upgrade.sh --site --preflight`，提前检查配置、镜像、磁盘和数据库。处理结果未知的任务，按[备份与回退](#upgrade-backup)关闭外部写入并保留恢复点。PG 和节点间网络保持可用。
2. **每台已部署角色的主机各执行一次 `sudo bash ./upgrade.sh --site`，任意顺序启动，不要等前一台执行完。** 例如 A 为应用机、B 为包内 PG、C 为 Worker，在三个终端分别启动。各节点会互相等待。默认无需输入备份编号或另跑停机命令。
3. 等所有主机报告 `Ready`，在每台运行 `sudo bash ./status.sh`，核对版本、角色和 Worker 租约。用原账号打开旧会话和附件，验证技能、专家安装、旧知识检索及新任务，通过后再开放流量。

升级器按阶段协调停写和备份。Control 迁移两库，Worker 扫描旧技能包、专家快照和知识库原件，自动去重、导入并校验。Control 确认 Worker 与知识库索引就绪后才恢复 Web。仅部署 Edge 的主机单独备份和更新，仍须等全站通过验收后再开放入口。

**进度与重试。** 在站点目录查看 `.upgrade.log`（本次运行日志）、`.upgrade-state`（尚未完成的本机操作）和 `.upgrade-backup`（包摘要与批次编号）。`upgrade-backups/<批次>/progress` 记录最近完成的同步阶段，独立 Edge 没有该文件。退出码 75 可能表示本机仍有升级进程或正在等待其他节点。先检查日志及各机启动情况。若进程已退出，保留所有进度记录和停止凭据，在受影响主机用同一新包重跑第 2 步。缺件、冲突和容量不足时先按[迁移说明](compose/migrate_resources.md)排障。若误用了旧版 `--bundle` 且本机已停机，先确认 PG 仍可用，保留原目录和记录，从同一新包改用 `--site`。

<a id="monolith"></a>

## 旧单体迁入多角色站点

本流程适用于用 PostgreSQL、Go 通信服务、本机 Docker 私有工作区卷运行的 Release 单体。它把原员工与专家 ID、历史和权限留在恢复的业务库，将旧专家分配到指定 Worker，并核对已恢复卷的实例身份。要求目标使用**独立的空 PG 实例、独立数据根和独立的工作区卷**。源站与目标 Worker 使用同名卷时，应放在不同 Docker Engine 上。另有 Enterprise 控制台、外部存储或自定义挂载时，单独清点、恢复并验收这些服务。

**1. 在源站取得一致备份。** 冻结员工入口、定时写入、通信写入、应用与沙箱。保留 PG 运行，按[备份步骤](#upgrade-backup)分别用 `pg_dump -Fc` 取得 `mosswork.dump` 和 `mosswork_im.dump`。记录原角色、授权、版本、员工 ID、专家 ID、代表性旧会话、附件和工作区内文件摘要。备份旧 `app/`、`media/`、通信密钥和原部署包。先在隔离环境还原源版本，核对原账号登录及旧数据。

下面的命令在源站私有备份目录执行。`SOURCE_DATA_ROOT` 取自原安装的 `MOSSWORK_DATA_ROOT`。从原安装记录确认 `SOURCE_ENV`（原运行环境文件的绝对路径）、`SOURCE_COMPOSE`（原版本的 `compose.release.yml` 绝对路径）和 `SOURCE_PROJECT`（原 Compose 项目名）。两库的备份文件写入当前私有备份目录。

```bash
set -euo pipefail
umask 077
old=(sudo docker compose --env-file "${SOURCE_ENV:?}" -f "${SOURCE_COMPOSE:?}" -p "${SOURCE_PROJECT:?}")
"${old[@]}" exec -T postgres pg_dump -U mosswork_bootstrap -Fc mosswork > mosswork.dump
"${old[@]}" exec -T postgres pg_dump -U mosswork_bootstrap -Fc mosswork_im > mosswork_im.dump
sudo tar --acls --xattrs --numeric-owner -cpf - -C "${SOURCE_DATA_ROOT:?}/app" . > app.tar
sudo tar --acls --xattrs --numeric-owner -cpf - -C "$SOURCE_DATA_ROOT/media" . > media.tar
sha256sum app.tar media.tar > files.sha256
```

在已停写的源 Docker 主机上取得工作区卷清单。以下命令在受保护的备份目录中以具备 Docker 权限的账号执行。导出当前站点专家的所有工作区卷；共享 Docker 主机要先按业务库的专家 ID 核对卷标签，保留其他站点的卷。已删除并重建过同名专家时，还要核对实例编号和原容器挂载。只把确认属于本站的卷名写入 `volumes.list`，每行一个。未曾创建工作区的专家可以没有卷。

```bash
docker volume ls --filter label=mosswork.agent.id --format '{{.Name}}'
# 把核对好的卷名保存为 volumes.list。下一行要求在 Bash 中运行。
set -euo pipefail
umask 077
mapfile -t volumes < volumes.list
if ((${#volumes[@]})); then
  docker volume inspect "${volumes[@]}" > source-volumes.json
else
  echo '[]' > source-volumes.json
fi
for volume in "${volumes[@]}"; do
  path=$(docker volume inspect --format '{{.Mountpoint}}' "$volume")
  sudo tar --numeric-owner --acls --xattrs -cpf - -C "$path" . > "$volume.tar"
done
sha256sum mosswork.dump mosswork_im.dump > databases.sha256
sha256sum source-volumes.json volumes.list > workspaces.sha256
for volume in "${volumes[@]}"; do sha256sum "$volume.tar" >> workspaces.sha256; done
```

**2. 在目标机准备空站。** 按[三机首装](#three-hosts)准备配置、指纹与签名包。启动目标 PG。在应用机从目标解包目录执行 `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role communication,control,web,edge --defer-init`，在执行机执行 `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role worker --node worker-a --defer-init`。`waiting_init` 表示本机已生成编排及目录，可进行数据恢复。下面的 `dc` 数组指定目标安装目录。示例使用 `/data/moss-server`；自定义安装根时，在以下所有应用、PG 和 Worker 命令中替换实际路径。

```bash
dc=(sudo docker compose --project-directory /data/moss-server --profile bootstrap)
"${dc[@]}" run --rm --no-deps -T initialize python /restore_monolith.py prepare
```

`prepare` 只接受空的目标业务库，写入与目标站点绑定的恢复标记。普通启动会等到导入完成。源站已经是多角色站点时，使用上一节的升级或节点恢复流程。

**3. 在数据库机恢复两个库。** 在保存备份文件的目录执行 `sha256sum -c databases.sha256`。分别以目标业务账号和通信账号还原对象，沿用目标库的属主、授权和凭据。`--single-transaction` 使每个库的一次还原可以整体回滚。若第二个库失败，保留已成功还原的第一个库，只重跑失败的那条命令。外部 PG 由 DBA 在独立目标实例执行对应的两次还原。

```bash
set -euo pipefail
pg=(sudo docker compose --project-directory /data/moss-server exec -T pg)
"${pg[@]}" pg_restore --single-transaction --no-owner --no-acl -U mosswork_app -d mosswork < mosswork.dump
"${pg[@]}" pg_restore --single-transaction --no-owner --no-acl -U im_app -d mosswork_im < mosswork_im.dump
```

**4. 恢复文件和卷。** 从一致备份恢复旧应用文件至应用机的 `DATA_ROOT/control/app/` 及执行机的 `DATA_ROOT/worker-a/app/`，完整保留原专家的实例目录、配置与加密材料。将媒体内容恢复至通信角色的 `DATA_ROOT/communication/media/`。保留目标角色目录原有的 `.moss-volume`、权限和新签发材料。原账号的登录密码及 JWT 密钥随数据库恢复。保留旧通信密钥备份用于回退，切换后由新站各角色使用配套签发的通信身份。员工需重新建立通信连接。

将 `app.tar`、`media.tar` 和 `files.sha256` 放入受保护的交接目录，核对 `sha256sum -c files.sha256`。`DATA_ROOT` 在每台目标机取自其持久配置。以下三条按角色分机执行，目标目录由上一步的 `--defer-init` 创建。GNU tar 的 `--no-overwrite-dir` 保留目标已有目录的权限，`--numeric-owner` 恢复归档中文件的 UID 和 GID。

```bash
# 应用机
sudo tar --numeric-owner --acls --xattrs --no-overwrite-dir --exclude='./.moss-volume' -xpf app.tar -C "${DATA_ROOT:?}/control/app"
# 执行机（将 worker-a 替换为接收原专家的节点）
sudo tar --numeric-owner --acls --xattrs --no-overwrite-dir --exclude='./.moss-volume' -xpf app.tar -C "${DATA_ROOT:?}/worker-a/app"
# 通信服务所在机
sudo tar --numeric-owner --acls --xattrs --no-overwrite-dir --exclude='./.moss-volume' -xpf media.tar -C "${DATA_ROOT:?}/communication/media"
```

在目标 Worker 的独立 Docker Engine 上核验并恢复工作区。目标 Worker 的宿主机需有 Python 3、Bash、GNU tar 和可访问目标 Docker Engine 的账号。下例使用 `docker volume inspect` 中的原标签和本地驱动，要求目标没有同名卷，避免覆盖其他数据。命令须在已核对的备份目录中执行。重试时先验证现有卷与备份的内容，再决定是否重新恢复。

```bash
set -euo pipefail
umask 077
sha256sum -c workspaces.sha256
mapfile -t volumes < volumes.list
for volume in "${volumes[@]}"; do
  if docker volume inspect "$volume" >/dev/null 2>&1; then echo "目标卷已存在 $volume" >&2; exit 1; fi
  python3 - "$volume" <<'PY'
import json, subprocess, sys
name = sys.argv[1]
with open("source-volumes.json") as source:
    record, = (v for v in json.load(source) if v["Name"] == name)
labels = record.get("Labels") or {}
if record["Driver"] != "local" or record.get("Options") or not labels.get("mosswork.agent.id"):
    raise SystemExit(f"请先核对源卷驱动、选项和专家标签 {name}")
command = ["docker", "volume", "create", "--driver", "local"]
for key, value in labels.items():
    command.extend(["--label", f"{key}={value}"])
subprocess.run([*command, name], check=True)
PY
  path=$(docker volume inspect -f '{{.Mountpoint}}' "$volume")
  sudo tar --numeric-owner --acls --xattrs -xpf "$volume.tar" -C "$path"
  sudo tar --compare --numeric-owner --file "$volume.tar" -C "$path"
done
if ((${#volumes[@]})); then
  docker volume inspect "${volumes[@]}" > restored-volumes.json
else
  echo '[]' > restored-volumes.json
fi
```

**5. 将恢复的实例分配给 Worker。** 将两份卷清单交给目标应用机，存入受保护的 `INVENTORY` 目录。确保容器内 UID 1000 可以读取挂载的两份文件。以下示例只挂载清单。导入时校验源库类型、未完任务、专家身份、目标 Worker 和卷标签。清单有差异时保留目标隔离，修正副本后重新执行。创建好映射后，运行时会拒绝为已恢复的实例悄悄创建空卷。

```bash
dc=(sudo docker compose --project-directory /data/moss-server --profile bootstrap)
"${dc[@]}" run --rm --no-deps -T \
  -v "$INVENTORY/source-volumes.json:/source.json:ro" \
  -v "$INVENTORY/restored-volumes.json:/restored.json:ro" \
  initialize python /restore_monolith.py finish --node worker-a \
  --source-volumes /source.json --restored-volumes /restored.json
```

在应用机从**原目标解包目录**重跑 `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role communication,control,web,edge`，等待两库迁移及常驻服务就绪。在执行机重跑 `sudo ./deploy.sh --install-dir "${ROOT:-/data/moss-server}" --role worker --node worker-a`。用原员工凭据登录，检查专家 ID、原会话回答、附件和文件 SHA-256，再在同一专家上执行新任务。核对 Control 的节点、执行回执及目标沙箱。通过前保留源站备份及停写状态。切换后回退时，先冻结新写入并核对新增数据，再用配套备份和原版本恢复入口。
