# moss-server 离线部署操作手册

本手册使用 Bash。示例站点为 `office`，A（`192.168.10.10`）运行控制面和 `worker-a`，B（`192.168.10.11`）可作为另一台执行机。请换成实际地址、版本标签和 SSH 账号。架构图、四个镜像的用途、网络方向及 Compose 查询命令见[架构说明](架构说明.md)。

| 当前要做什么 | 从哪里开始 | 在哪台机器执行部署 |
| --- | --- | --- |
| 只有 A，首次上线整套服务 | [第 1 节](#first-install)，完成 1.1–1.4 和 1.6 | A 使用 `all-in-one --node worker-a`。 |
| A、B 都已规划，首次上线 | [第 1 节](#first-install)，完成 1.1–1.6 | 先在 A 首装，再将已签发的节点包交给 B，在 B 安装 `worker-b`。 |
| A 已上线，现在接入新执行机 | [第 2 节](#expand) | 先在 A 登记一个新节点，再在新机安装 Worker。首装已预登记的节点直接使用原凭据。 |

<a id="first-install"></a>

## 1. all-in-one 首次部署（单机或多机）

`all-in-one` 指 **A 本机**运行 Edge、Web、Control、通信、PostgreSQL 和一个 Worker。多机首装时，额外执行机只运行各自的 Worker。所有员工使用 A 的同一个入口。

<a id="prerequisites"></a>

### 1.1 在 A 和每台执行机检查环境

目标机使用 Linux amd64、Docker Engine、Docker Compose v2，以及 Bash、tar、gzip、sha256sum、flock 和 GNU coreutils。Worker 使用本机 Docker socket，要求 Docker 支持内存及 swap 限额。在每台目标机检查平台、Compose 和数据盘挂载。下面约定有管理员权限的账号用 sudo 运行 Docker，示例数据盘挂载点为 /srv。

```sh
sudo docker info --format '{{.OSType}}/{{.Architecture}} memory={{.MemoryLimit}} swap={{.SwapLimit}}'
sudo docker compose version
df -h /srv
ip -4 addr show
sudo docker info --format '{{.DockerRootDir}}'
sudo ss -lnt
```

执行机应显示 `linux/x86_64` 或 `linux/amd64`，且 `memory=true swap=true`。需要预先准备 Worker 能访问的模型服务、模型名称及凭据，供员工任务验收。

| 命令选项 | 怎样判断 |
| --- | --- |
| `docker info --format` | 按给定模板只显示需要的 Docker 字段。第一次读平台和限额能力，第二次读 Docker 镜像与卷所在的数据目录。 |
| `docker compose version` | 应打印 Compose v2 的版本号。缺少插件时先为目标机安装 Compose v2。 |
| `df -h /srv` | `-h` 用易读单位显示容量。将路径换成实际数据盘、上传目录以及上一步查出的 Docker 数据目录，核对各自的 `Avail`。 |
| `ip -4 addr show`、`ss -lnt` | `-4` 只列 IPv4。对 `ss`，`-l` 表示监听，`-n` 显示数字端口，`-t` 只看 TCP。新站预留的 IP 必须属于该机，预留端口应可绑定。 |

<a id="unpack"></a>

### 1.2 在各机核验并解压同一版本

若下载的是 GitHub Actions 的 `offline-compose-v0.0.16-linux-amd64.zip`，先解开外层 ZIP。下面这条在放有 ZIP 的交付机执行。`-d delivery` 将内容解到 `delivery/`，其中有服务器归档 `.tar.gz`、同名校验文件 `.tar.gz.sha256` 和下载辅助脚本。将归档和校验文件一起上传到每台本次要安装的主机。若拿到的已经是归档与校验文件，直接从下一段开始。

```bash
unzip offline-compose-v0.0.16-linux-amd64.zip -d delivery
```

若使用正式 GitHub Release 的分片发布，交付方可先在联网机设置 `TAG=v0.0.16`（按实际版本替换），再运行该 Release 的 `bash fetch-bundle.sh --tag "$TAG" --output ./delivery`。`--tag` 选择与下载器配套的完整发布标签，`--output` 指定生成整包和校验文件的目录。离线目标机只需接收这两个文件。

在 **每台目标机的文件交接目录**打开 Bash，执行下面一段。`TAG` 取实际文件名中 `moss-server-` 与 `-linux-amd64` 之间的全部字符。比如正式包用 `v0.0.16`，收到 `moss-server-v0.0.16-offline.3-linux-amd64.tar.gz` 则用 `v0.0.16-offline.3`。

```bash
set -e
TAG=v0.0.16
BUNDLE="moss-server-${TAG}-linux-amd64"
sha256sum -c "${BUNDLE}.tar.gz.sha256"
tar -xzf "${BUNDLE}.tar.gz"
cd "$BUNDLE"
cat VERSION images.tsv
```

| 命令 | 参数与预期结果 |
| --- | --- |
| `set -e`、`TAG=…`、`BUNDLE=…` | 在这段 Bash 操作中，校验等命令失败时停止。`TAG` 保存发行标签，`BUNDLE` 拼出文件名前缀及解包目录名。 |
| `sha256sum -c` | 按文件内的摘要与归档名核验内容。应打印归档名和 `OK`。校验文件的来源或摘要应通过可信交付渠道核对。 |
| `tar -xzf`、`cd` | `-x` 解包，`-z` 解 gzip，`-f` 指定归档。解包后进入同名目录，应能看到 `deploy.sh`、`init.sh`、`images/`、`compose/`、`config/` 和手册。 |
| `cat VERSION images.tsv` | 第一项是本包版本，其后四行依次按列显示镜像种类、Docker 引用和完整镜像 ID。 |

单独收到的新版手册可与旧版归档并排保存。解包目录里的发行文件会由 `SHA256SUMS` 校验。

### 1.3 在 A 填写站点配置，选择单机或多机

在 **A 的解包目录**执行以下命令。第一条将样例复制成安装器会读取的文件，第二条用编辑器打开它。使用 vi 时按 `i` 编辑，按 Esc 后输入 `:wq` 保存退出。

```bash
cp config/site.env.example config/site.env
vi config/site.env
```

**可直接改地址的单机 HTTP 配置。** 假定 A 的私网地址为 `192.168.10.10`，数据盘挂在 `/srv`。把下面整段作为 `config/site.env`，逐处换成客户现场的值。配置文件每行一个键，`WORKERS` 的完整 JSON 放在同一行。

```dotenv
SITE_ID=office
DATA_ROOT=/srv/mosswork
PUBLIC_URL=http://192.168.10.10:8080
CONTROL_URL=http://192.168.10.10:8091
EDGE_IP=192.168.10.10
PG_ENDPOINT=192.168.10.10:5432
IM_ENDPOINT=192.168.10.10:8090
WEB_ENDPOINT=192.168.10.10:18080
CONTROL_ENDPOINT=192.168.10.10:18081
RESOURCE_PROFILE=4g
WORKERS='[{"id":"worker-a","ip":"192.168.10.10","port":18088,"slots":2}]'
```

**多机首装**使用同一份配置，将上面的 `WORKERS` 行替换为下面一行，再开始 A 的安装。有更多执行机时，在这行中继续追加各自的对象。A 会一次为清单内每个节点签发材料。

```dotenv
WORKERS='[{"id":"worker-a","ip":"192.168.10.10","port":18088,"slots":2},{"id":"worker-b","ip":"192.168.10.11","port":18088,"slots":2}]'
```

| 配置 | 本例如何填写及核对 |
| --- | --- |
| `SITE_ID`、`DATA_ROOT` | 全站使用同一站点 ID。各机的 `/srv/mosswork` 是本机数据盘上的专用目录，新站从空目录开始。 |
| `PUBLIC_URL`、`CONTROL_URL`、`EDGE_IP` | PUBLIC_URL 供员工登录，CONTROL_URL 供 Worker 注册，两者都到 A 的 `EDGE_IP`，分别使用 8080、8091。B 必须能访问 A 的节点入口。 |
| `PG_ENDPOINT`、`IM_ENDPOINT` | 本例都在 A，分别监听 5432、8090。允许执行机连接。 |
| `WEB_ENDPOINT`、`CONTROL_ENDPOINT` | 本例都在 A，分别监听 18080、18081，由 Edge 转发。Web 也直接连接 Control。四个端点都写私网 IPv4 和端口。 |
| `WORKERS` | `id` 对应部署参数和节点包名，`ip` 是节点本机私网地址，`port` 是 Web 必须能访问的监听端口，`slots` 是本节点的任务及沙箱槽位。相同端口可用于不同主机。 |
| `RESOURCE_PROFILE` | 按站点可用资源选择 `4g`、`8g` 或 `16g`。本例用 `4g`，每个节点声明 2 个槽位。 |

样例使用 HTTP，可以直接进行 1.4。使用 HTTPS 的站点先完成下方证书配置。配置字段的完整格式和可选项见[架构说明](架构说明.md#站点配置与网络方向)。

#### 使用 HTTPS 时准备证书

员工和 Control 入口可独立选 HTTP 或 HTTPS。受控内网可设 `PUBLIC_URL=http://192.168.10.10:8080`、`CONTROL_URL=http://192.168.10.10:8091`，两个入口均无需证书。HTTP 明文传输凭据。Control 使用 HTTP 域名时，Worker 固定连接已签发的 `EDGE_IP` 并保留 URL 的 Host。

每个 HTTPS 入口都要在 Edge 机安装对应的证书链和私钥。先运行 `sudo install -d -m 0700 /etc/mosswork/tls`，再用 `sudo install -m 0600` 将文件安装为 `public-cert.pem`、`public-key.pem` 或 `control-cert.pem`、`control-key.pem`。证书 SAN 应匹配 URL 的域名或 IP。Control 使用内部 CA 时，签发前还要在**签发机**的同一目录放入 `control-ca.pem`，Worker 从自己的签名材料取得 CA。员工设备需信任员工入口的证书链。

例如仅员工入口使用 HTTPS 时，把 `PUBLIC_URL` 改为 `https://employees.example.com`，在 Edge 的私网 IP 预留 443，保留原 `CONTROL_URL`。在 Edge 机执行以下示例，源文件名换成证书交付方提供的文件。

```bash
sudo install -d -m 0700 /etc/mosswork/tls
sudo install -m 0600 employees-fullchain.pem /etc/mosswork/tls/public-cert.pem
sudo install -m 0600 employees-key.pem /etc/mosswork/tls/public-key.pem
```

`install -d` 创建目录，`-m 0700` 允许属主进入和读写目录，`-m 0600` 使文件仅属主可读写。若节点入口也选 HTTPS，例如 `https://control.example.com:8091`，在首次签发和部署前，按下例把对应文件放到 A。内网 CA 颁发时额外执行最后一行，提供 CA 公共证书链，CA 私钥由颁发机构保管。

```bash
sudo install -d -m 0700 /etc/mosswork/tls
sudo install -m 0600 control-fullchain.pem /etc/mosswork/tls/control-cert.pem
sudo install -m 0600 control-key.pem /etc/mosswork/tls/control-key.pem
# 仅在节点入口使用内部 CA 时执行
sudo install -m 0600 internal-ca.pem /etc/mosswork/tls/control-ca.pem
```

### 1.4 在 A 启动整套服务

在 **A 的解包目录**执行以下命令。部署前核对 `config/site.env`，首次运行会将它安装为 `/etc/mosswork/site.env`，后续操作读取这份持久配置。

```bash
sudo ./deploy.sh --role all-in-one --node worker-a
sudo /opt/moss-server/current/deploy.sh status
```

| 命令或参数 | 作用和预期结果 |
| --- | --- |
| `sudo ./deploy.sh` | 用管理员权限运行解包目录的安装器。它校验并加载本机镜像，生成 Compose 配置，启动 PG，运行两库迁移，初始化站点并依次启动服务。 |
| `--role all-in-one --node worker-a` | 选择 A 的六个常驻服务，并从 `WORKERS` 中选定本机执行节点。成功时输出 `Ready: all-in-one worker-a`。 |
| `/opt/moss-server/current/deploy.sh status` | 用已安装版本列出 A 的容器，并向本机 Control 查询全站节点。此时应看到 A 的六个常驻服务和就绪的 `worker-a`。其他预配节点将在各自启动后就绪。 |

**单机首装**接下来执行 1.6。**多机首装**继续 1.5。在 A 检查 B 的专属材料已经生成，并通过独立可信渠道将指纹值交给 B 的运维人员。

```bash
sudo ls -l /etc/mosswork/enrollment/outbox/worker-b.tar
sudo cat /etc/mosswork/site.fingerprint
```

`ls -l` 显示包的权限、大小和文件名，`cat` 打印站点公钥指纹。此时可直接分发凭据，跳过 `add-worker`。

<a id="worker-install"></a>

### 1.5 多机首装时交付凭据并启动各 Worker

B 先按 1.1、1.2 检查主机并进入解包目录。下表列的是公共离线包之外还要交接的三个文件。将下列操作逐台应用到其他执行机时，把 SSH 目的地址和所有 `worker-b` 替换为该机配置的地址和节点 ID。

| 文件 | 从 A 取得 | 安装到 B |
| --- | --- | --- |
| 站点配置 | `/etc/mosswork/site.env` | 解包目录的 `config/site.env`，首次安装时脚本复制到 `/etc/mosswork/site.env`。 |
| 站点指纹 | `/etc/mosswork/site.fingerprint` | `/etc/mosswork/site.fingerprint` |
| B 的签名凭据包，保留 tar 原样 | `/etc/mosswork/enrollment/outbox/worker-b.tar` | `/etc/mosswork/enrollment/inbox/worker-b.tar` |

**在 A 发送文件。** 以下命令在 **A** 的 Bash 中执行，假定 B 上的接收账号为 `ops`，已允许 SSH 登录并核实主机身份。替换为现场账号和 B 地址。

```bash
set -o pipefail
sudo tar -C /etc/mosswork -cf - site.env site.fingerprint enrollment/outbox/worker-b.tar |
  ssh -T ops@192.168.10.11 'set -e; umask 077; install -d -m 0700 "$HOME/moss-enrollment"; tar -xf - -C "$HOME/moss-enrollment"'
```

`-C /etc/mosswork` 让 tar 从该目录读取三个相对路径，`-c` 创建归档，`-f -` 把归档写到标准输出。管道把内容直接送入 SSH。`ssh -T` 禁用伪终端，保留二进制数据。`set -o pipefail` 使任一侧失败都会反映在命令结果里。接收端 `set -e` 遇错退出，`umask 077` 限制新建文件权限，`install -d -m 0700` 创建账号独占目录，`tar -xf - -C` 从标准输入解包到指定目录。成功时命令退出码为 0，B 的交接目录中有配置、指纹及 `enrollment/outbox/worker-b.tar`。使用受保护介质时交付相同三项，保留相对路径。站点签发私钥留在 A。

**在 B 安装文件并启动 Worker。** 登录 **B**，在刚解压的版本目录执行。先按独立可信渠道从 A 运维取得指纹值，运行前两行核对，匹配后再安装材料。

```bash
HANDOFF="$HOME/moss-enrollment"
cat "$HANDOFF/site.fingerprint"
```

```bash
install -m 0600 "$HANDOFF/site.env" config/site.env
sudo install -d -m 0700 /etc/mosswork /etc/mosswork/enrollment/inbox
sudo install -m 0600 "$HANDOFF/site.fingerprint" /etc/mosswork/site.fingerprint
sudo install -m 0600 "$HANDOFF/enrollment/outbox/worker-b.tar" /etc/mosswork/enrollment/inbox/worker-b.tar
sudo ./deploy.sh --role worker --node worker-b
```

`install -d -m 0700` 创建仅管理员可访问的目录，`install -m 0600` 限制文件读取。第一条复制站点配置，第二条创建接收目录，接着两条将指纹和节点材料放到 B 的持久目录。`--role worker` 仅安装执行服务，`--node worker-b` 对应站点配置中的 ID 和同名签名包。安装器加载应用镜像，校验节点身份和依赖，启动本机 Worker 并等待 Control 租约生效。成功标志是 `Ready: worker worker-b`。重试时保持原节点 ID、原数据盘和原节点材料。

<a id="verify-nodes"></a>

### 1.6 核对节点就绪并从员工端验收

**单机**在 A 执行以下命令。`check` 检查所选角色的监听和依赖，`--node` 指向本机 Worker。两条检查应分别以 `Checks passed` 结束。多机首装请等各远端 Worker 启动后再检查 Web，它会探测配置内的全部节点。

```bash
sudo /opt/moss-server/current/deploy.sh check --role worker --node worker-a
sudo /opt/moss-server/current/deploy.sh check --role web
```

**多机**逐台检查远端 Worker，最后在 A 检查全站。

在 **B** 检查本节点。使用 `current` 表示检查已经安装并启用的版本。

```bash
sudo /opt/moss-server/current/deploy.sh check --role worker --node worker-b
```

`check` 检查本机配置和依赖，`--role worker --node worker-b` 选择 B 的监听地址、运行代次、卷及连接目标。现场应看到到 PG、IM、Control 的连接检查通过，末行含 `Checks passed`。该命令也可用于排障。确认已注册且可接任务，还要看 A 上的租约和业务结果。

在 **A** 检查 Web 能看到新节点，然后从 Control 查询实际节点状态。

```bash
sudo /opt/moss-server/current/deploy.sh check --role web
sudo /opt/moss-server/current/deploy.sh status
```

第一条从 Web 的网络环境探测 PG、IM、Control 及当前配置里的每个 Worker，核对 `web WORKERS.worker-b` 显示 `OK` 并以 `Checks passed` 收尾。第二条先列出 A 的 Compose 容器，再由 Control 返回全站节点。应看到 `worker-a`、`worker-b` 两行均为 `ready`。在 B 上运行同一条 `status` 只能列出 B 的本地容器。

在 A 的受控终端用 `sudo less /etc/mosswork/initial-admin` 读取首次管理员凭据，按 `q` 退出。用浏览器或客户端打开配置的 `PUBLIC_URL`（本例为 `http://192.168.10.10:8080`），首次登录后修改密码。按[员工任务验收](#用员工账号验收首笔任务)配置模型、创建专家、发送任务并读回工作区文件。记录任务号、专家 ID 和所在节点。

<a id="expand"></a>
<a id="扩容与就绪检查"></a>

## 2. 上线后新增 Worker 节点

先看 **A 持久配置**里的 `WORKERS` 和签发目录。如果目标节点已在首次安装时配置，且对应的 `outbox/<节点ID>.tar` 已生成，直接进行 2.2。以下以原来只有 A、现需增加 B 为例。若站点已有多个节点，请保留它们的原顺序和内容，一次追加一个新节点。

### 2.1 在 A 追加配置并登记新节点

在同时承担签发和 Control 的 **A** 执行 `sudoedit /etc/mosswork/site.env`。用管理员权限打开持久配置，只在原有 `WORKERS` 数组末尾追加 B。原站点只有 A 时，更新后的整行如下。

```dotenv
WORKERS='[{"id":"worker-a","ip":"192.168.10.10","port":18088,"slots":2},{"id":"worker-b","ip":"192.168.10.11","port":18088,"slots":2}]'
```

保存后在 **A** 执行以下命令。

```bash
sudo /opt/moss-server/current/deploy.sh add-worker --role control --node worker-b
sudo ls -l /etc/mosswork/enrollment/outbox/worker-b.tar
sudo cat /etc/mosswork/site.fingerprint
```

`add-worker` 将节点写入站点拓扑并签发凭据。`--role control` 使用本机控制服务，`--node worker-b` 精确选择刚追加的节点。成功标志是 `Registered worker-b`，并且第二条命令能列出新包，第三条显示可独立核对的指纹。脚本会校验并平滑重载 A 上的 Edge，已有服务可继续运行，无需重启 A。Edge 单独部署的站点按[角色拆分说明](#首装与角色拆分)在 Edge 机同步并重载。

### 2.2 将凭据交给 B，安装并检查

1. **在 B 准备环境和离线包。** 按 [1.1](#prerequisites) 检查 Docker 能力，按 [1.2](#unpack) 核验并解压与 A 相同的版本。
2. **在 A 发出三个文件，在 B 安装到位。** 按 [1.5 的路径表和复制命令](#worker-install) 交付已更新的配置、已核对的指纹、B 专属的 tar。B 的 `inbox/` 中应有 `worker-b.tar`。
3. **在 B 的解包目录启动。** 执行 `sudo ./deploy.sh --role worker --node worker-b`。安装器选择 B 的凭据、加载应用镜像并启动本机 Worker。出现 `Ready: worker worker-b` 后，执行 `sudo /opt/moss-server/current/deploy.sh check --role worker --node worker-b`，确认连接检查通过。
4. **在 A 验收。** 执行 `sudo /opt/moss-server/current/deploy.sh check --role web` 验证 Web 到 B 的访问，再执行 `sudo /opt/moss-server/current/deploy.sh status` 查看全站租约。应同时看到 `worker-a` 和 `worker-b` 为 `ready`。
5. **用员工账号复核。** 从原专家读回扩容前写入的文件，再创建新专家、运行任务并核对实际分配节点。新专家按归属与可用容量选择节点。[员工任务验收](#用员工账号验收首笔任务)

## 用员工账号验收首笔任务

1. 在已能访问员工入口的电脑上，用浏览器打开 `PUBLIC_URL`。桌面客户端的“服务器地址”也填此完整 URL，保留协议和端口。员工在登录页完成滑块验证。使用内部 CA 的 HTTPS 站点，需让浏览器和原生客户端所用的系统信任库分别信任站点证书链。在两端各登录一次、发送消息，确认能逐步收到回复。
2. 管理员在模型设置中添加现场模型提供商，填写接入端点、凭据、模型 ID，启用模型并给测试员工开通该模型。用员工账号登录，选择“新建专家”，发送一个有明确预期回答的任务。确认能看到回复、重新打开会话仍可看到历史。
3. 在专家工作区新建 `deployment-check.txt`，写入本次验收的唯一标记。重新打开该文件并核对内容。记录员工、专家 ID、任务号、入口 URL 和标记。
4. 若要验收从 A 扩到 B，在扩容前用员工甲完成上述步骤，扩容后先用甲读回同一文件，再用另一名员工创建新专家。为可重复地验证 B，**新建验收站**时可将 A、B 都配置为 `slots=1`。保持甲在 A 的专家沙箱活动，在管理员“高级设置 → 执行节点”确认 A 的沙箱占用为 1/1、B 为 0/1 且就绪，随即让员工乙创建专家。生产站点按实际配置和租约选点，同一员工已有专家的节点享有优先权。

```bash
# 在 A 执行。替换 RUN_ID 为实际任务号。仅在已部署 B 时查询 worker-b。
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T control mosswork execution workspaces --node worker-a
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T control mosswork execution workspaces --node worker-b
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T control mosswork execution list --state completed --limit 100
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T control mosswork execution inspect RUN_ID
```

`-p` 选择当前站点的 Compose 项目，`-f` 选择安装器生成的配置。`exec -T control` 在已经运行的 Control 容器里执行命令。`workspaces` 列出专家、节点和工作区卷。`list` 按状态列出任务，按 `agent_id`、`thread_id` 与验收会话匹配，复制该行 `run_id` 给 `inspect`。`--state completed` 仅查成功结束的任务，`--limit 100` 每页最多取 100 条，`inspect RUN_ID` 展示该任务待核对的模型用量和工具回执。若超过一页，加 `--after 上页最后一个run_id` 继续查。如任务尚未完成，改查 `running`、`failed` 或 `unknown`。`completed`、员工端收到预期回复且能读回原文件，三项都满足才记为端到端通过。

| 签收记录 | 运维填写 |
| --- | --- |
| 安装版本、整包 SHA-256、日期、执行人 | |
| 各主机、角色、员工入口及 Control 入口 | |
| 单机首笔任务号、专家 ID、节点、读回标记 | |
| 扩容后旧文件读回、新任务号与实际节点（如适用） | |
| 浏览器、桌面客户端及模型服务验证结果 | |

## 首装与角色拆分

本节适用于分开初始化、控制机不运行 Worker，或数据库、通信等角色使用独立主机的站点。

需要分步初始化时，首次执行 `sudo ./deploy.sh --role all-in-one --node worker-a --defer-init`，看到 `waiting_init` 后在原解包目录执行 `sudo ./init.sh --role all-in-one --node worker-a`。控制面集中、Worker 分机时，控制机执行 `sudo ./deploy.sh --role control-host`，就绪后向每个 Worker 分发材料。

分角色部署时，在唯一签发机执行 `sudo ./init.sh --prepare-site`。通过受保护渠道将 `/etc/mosswork/enrollment/outbox/` 下对应角色或节点的 tar 交给接收机。以 worker-b 为例，在接收机的交接目录执行下列命令。先通过独立可信渠道核对 `site.fingerprint` 的内容。

```sh
sudo install -d -m 0700 /etc/mosswork /etc/mosswork/enrollment/inbox
sudo install -m 0600 site.fingerprint /etc/mosswork/site.fingerprint
sudo install -m 0600 worker-b.tar /etc/mosswork/enrollment/inbox/worker-b.tar
```

各机回到解包目录，按表中顺序操作。接收机使用自己的角色包，如 `control.tar` 或 `pg.tar`。站点签发私钥和整套 outbox 留在签发机。

把同一站点配置复制到各台新机解包目录的 `config/site.env`，其中各 `*_ENDPOINT` 填对应角色所在主机的 IP。把签发机设在 Control 机，便于以后原地增发节点。每个目标角色需要的入站文件是角色名加 `.tar`，Worker 使用节点名加 `.tar`。`--prepare-site` 生成站点身份、每个接收方的材料和指纹，输出的 `Site fingerprint` 用于后续核对。

| 顺序 | 主机 | 包内命令 |
| --- | --- | --- |
| 1 | PG | `sudo ./deploy.sh --role pg` |
| 2 | Control | `sudo ./deploy.sh --role control --defer-init`，随后 `sudo ./init.sh --role control --migrate-only` 完成两库迁移 |
| 3 | 通信 | `sudo ./deploy.sh --role communication` |
| 4 | Control | `sudo ./init.sh --role control` 完成初始化并启动 Control |
| 5 | Web、Edge | 分别执行 `sudo ./deploy.sh --role web` 和 `sudo ./deploy.sh --role edge` |
| 6 | 各 Worker | `sudo ./deploy.sh --role worker --node worker-b`，节点名按本机材料填写 |

`--defer-init` 在准备本机角色后返回 `waiting_init`。角色包含 PG 时会先启动并等待 PG。随后运行的 `init.sh` 复用站点配置和角色材料。`--migrate-only` 仅完成通信库与业务库迁移，之后仍要执行表中第 3、4 步。每个常驻角色应出现对应的 `Ready` 输出，再推进下一步。

例如新站只把 PG 部署到 B，其余角色都在 A，则 `PG_ENDPOINT` 使用 B 的私网地址。先在 A 签发并向 B 交付 `pg.tar`。第 1 步在 B 执行，第 2 至 6 步依次在 A 的同一个解包目录执行，Worker 的 `--node` 填 A 的节点 ID。对已上线站点迁出既有 PG，需要另行安排两库备份、停写和数据切换。

如果 Edge 单独部署，在 B 开始注册前，先在 Edge 机更新 `/etc/mosswork/site.env` 和 `/etc/mosswork/enrollment/inbox/edge.tar`，重新执行 `sudo ./deploy.sh --role edge`。在该机执行以下命令，让运行中的代理载入新 Worker 的来源地址。项目名按 `SITE_ID` 替换。独立 Web 机也要同步持久配置，以便其连接检查覆盖 B。

```sh
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T edge nginx -t
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T edge nginx -s reload
```

`exec -T edge` 在运行的 Edge 容器中执行命令。`nginx -t` 校验证书和配置文件，看到校验通过后再执行 `nginx -s reload`，让主进程平滑载入新配置。随后在 B 做节点连接检查并在 Control 查到 `ready`。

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
compose=(sudo docker compose -p moss-office -f /etc/mosswork/compose.json)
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
sudo ./deploy.sh recover-worker --node "$node" --incarnation "$generation"
sudo ./deploy.sh check --role worker --node "$node"
```

恢复成功应看到 `Ready: worker worker-b` 和 `Checks passed`，再到 A 查询该节点的新代次与 `ready` 状态，读回原专家文件。
