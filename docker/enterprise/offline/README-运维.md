# moss-server 离线部署操作手册

本手册面向拿到完整 Linux amd64 交付包的运维人员。以下命令使用 Bash，每条部署命令只管理执行它的那台服务器。应用、数据库、通信服务、入口代理和初始化作业均通过 Docker 运行。Worker 在本机 Docker Engine 中按需启动专家沙箱。

| 客户提供的机器 | 首次上线怎么做 |
| --- | --- |
| 一台服务器 A | 在 A 完成准备、配置和单机首装。A 同时承担控制面和第一个 Worker。 |
| A 已上线，新加 B | 在 A 登记新节点，将专属材料交给 B，然后在 B 安装 Worker。员工继续访问 A 的原入口。 |
| 控制机 A、若干执行机 | 配置里预先写好各 Worker。在 A 安装 `control-host`，分发每台执行机自己的材料，分别安装 `worker`。 |
| 数据库、Web 等有独立主机 | 先在 Control 主机准备站点，再按“首装与角色拆分”中的顺序逐机执行。 |

## 准备目标机

目标机使用 Linux amd64、Docker Engine、Docker Compose v2，以及 Bash、tar、gzip、sha256sum、flock 和 GNU coreutils。Worker 使用本机 Docker socket，要求 Docker 支持内存及 swap 限额。在每台目标机检查平台、Compose 和数据盘挂载。

```sh
sudo docker info --format '{{.OSType}}/{{.Architecture}} memory={{.MemoryLimit}} swap={{.SwapLimit}}'
sudo docker compose version
df -h /srv
ip -4 addr show
sudo docker info --format '{{.DockerRootDir}}'
sudo ss -lnt
```

第一条应显示 `linux/x86_64` 或 `linux/amd64`，执行机的 `memory` 和 `swap` 应均为 `true`。这里检查的是 Docker 能否施加相应限额。第二条确认已安装 Compose v2。用 `df -h` 分别检查上传目录、数据盘和 Docker 根目录所在的文件系统，要能同时容纳压缩包、解压目录、展开的镜像和业务数据。用 `ip` 确认监听 IP 属于本机，用 `ss` 排查端口占用。受限网络中，需要预先准备可由 Worker 访问的模型服务、模型名称及接入凭据，供首次业务验收使用。

## 准备站点和监听地址

把 `.tar.gz` 和同名 `.tar.gz.sha256` 放到每台目标机的同一交接目录，通过独立可信渠道核对摘要。已收到整包即可开始。如果交付方从正式 GitHub Release 取包，在联网交付机运行该 Release 的 `bash fetch-bundle.sh --tag "$TAG" --output ./delivery`，再上传合并后的归档与摘要。目标机安装过程中无需访问 GitHub。

```sh
set -e
# 在交接目录执行。按收到的文件名替换完整标签，保留前缀 v。
TAG=v0.0.16-offline.3
BUNDLE="moss-server-${TAG}-linux-amd64"
sha256sum -c "${BUNDLE}.tar.gz.sha256"
tar -xzf "${BUNDLE}.tar.gz"
cd "$BUNDLE"
cp config/site.env.example config/site.env
vi config/site.env
```

`sha256sum -c` 必须打印该归档的 `OK`。`tar -xzf` 会创建与归档同名的目录，包含安装脚本、运维手册、样例和四份镜像。`cp` 仅在新机首次安装前执行一次，`vi` 修改刚复制的站点配置。安装脚本会按角色校验并装载镜像。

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

`SITE_ID` 决定 Compose 项目名，例如 `office` 对应 `moss-office`。站点和节点 ID 使用小写字母开头，最长 48 个字符，仅含小写字母、数字、短横线。`DATA_ROOT` 为各主机本地持久目录的绝对路径。`RESOURCE_PROFILE` 可选 `4g`、`8g`、`16g`。`slots` 设置本节点向 Control 声明的任务容量和沙箱槽位，按可提供的资源填写。每站可配置 1 至 16 个 Worker。

各机使用本站的配置。首次部署会把配置保存为 `/etc/mosswork/site.env`，后续从该文件读取。新站点的 `DATA_ROOT` 选专用空目录。下表沿用包内示例的私网地址，部署前换成各角色宿主机实际拥有的地址。不同主机可用同一端口，同一 IP 上各监听器需分配不同端口。

| 配置 | 实际监听及访问方 |
| --- | --- |
| `EDGE_IP`、`PUBLIC_URL` | Edge 使用 host 网络，在本机 `EDGE_IP` 和 URL 端口监听。员工浏览器、桌面端访问此 URL。域名需在员工侧解析到入口地址。 |
| `CONTROL_URL` | Edge 在同一私网 IP 的另一个端口接收 Worker 请求，仅向配置的 Worker 来源 IP 放行 `/_cluster/worker/`。员工入口屏蔽 `/_cluster/`。 |
| `WEB_ENDPOINT`、`CONTROL_ENDPOINT` | 对应宿主私网端口发布到各自容器的 `8088`。Edge 分别转发到这两个端点，Web 也直接访问 Control。 |
| `PG_ENDPOINT`、`IM_ENDPOINT` | 对应宿主私网端口分别发布到容器的 `5432`、`8090`。按角色放行数据库及通信连接。 |
| `WORKERS` 中的 `ip`、`port` | Worker 使用 host 网络，直接监听节点的私网 IP 和所填端口。例如 Web 访问 `192.168.10.11:18088`，该 Worker 的进程和就绪探针也使用这个地址。 |

员工和 Control 入口可独立选 HTTP 或 HTTPS。受控内网可设 `PUBLIC_URL=http://192.168.10.10:8080`、`CONTROL_URL=http://192.168.10.10:8091`，两个入口均无需证书。HTTP 明文传输凭据。Control 使用 HTTP 域名时，Worker 固定连接已签发的 `EDGE_IP` 并保留 URL 的 Host。

每个 HTTPS 入口都要在 Edge 机安装对应的证书链和私钥。先运行 `sudo install -d -m 0700 /etc/mosswork/tls`，再用 `sudo install -m 0600` 将文件安装为 `public-cert.pem`、`public-key.pem` 或 `control-cert.pem`、`control-key.pem`。证书 SAN 应匹配 URL 的域名或 IP。Control 使用内部 CA 时，签发前还要在**签发机**的同一目录放入 `control-ca.pem`，Worker 从自己的签名材料取得 CA。员工设备需信任员工入口的证书链。

例如仅员工入口使用 HTTPS 时，把 `PUBLIC_URL` 改为 `https://employees.example.com`，在 Edge 的私网 IP 预留 443，保留原 `CONTROL_URL`。在 Edge 机执行以下示例，源文件名换成证书交付方提供的文件。

```bash
sudo install -d -m 0700 /etc/mosswork/tls
sudo install -m 0600 employees-fullchain.pem /etc/mosswork/tls/public-cert.pem
sudo install -m 0600 employees-key.pem /etc/mosswork/tls/public-key.pem
```

## 首装与角色拆分

单机在解包目录执行下列命令。成功后从 Control 机的 `/etc/mosswork/initial-admin` 领取首次凭据，在员工入口登录并修改密码。

```sh
sudo ./deploy.sh --role all-in-one --node worker-a
sudo /opt/moss-server/current/deploy.sh status
```

第一条中的 `--role all-in-one` 会在本机启动 PG、通信、Control、Web、Edge 和一个 Worker；`--node worker-a` 从 `WORKERS` 精确选取该执行节点。看到 `Ready: all-in-one worker-a` 后再执行第二条。`status` 列本机 Compose 容器，并在本机 Control 中查询集群节点；核对 `worker-a` 显示 `ready`。一次性迁移容器成功退出属于正常情况。登录服务器地址填上例的 `http://192.168.10.10:8080`。用 `sudo less /etc/mosswork/initial-admin` 在受控终端领取凭据，按 `q` 退出。

| 文件或目录 | 安装后如何使用 |
| --- | --- |
| `/opt/moss-server/current/` | 当前已生效版本的脚本。首次部署返回成功后，用这里的脚本查询、检查或扩容。 |
| `/etc/mosswork/site.env` | 持久配置。后续修改这里，已安装机器以此文件为准。 |
| `/etc/mosswork/enrollment/` | outbox 存签发材料，inbox 存本机接收材料。按角色和节点交接。 |
| `/etc/mosswork/compose.json` | 安装器生成的本机 Compose 配置，供查询容器及日志。文件可能含连接凭据。 |
| `DATA_ROOT`、Docker 工作区卷 | 数据库、角色状态及专家文件需按站点一致备份，同时保管站点密钥。 |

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

## 扩容与就绪检查

**在 A 登记 B。** 例中 A 为 `192.168.10.10`、B 为 `192.168.10.11`。在 A 执行 `sudoedit /etc/mosswork/site.env`，用下面一行替换原 `WORKERS` 行。保留原节点的顺序、地址、端口和容量，新节点使用 B 的地址。

```dotenv
WORKERS='[{"id":"worker-a","ip":"192.168.10.10","port":18088,"slots":2},{"id":"worker-b","ip":"192.168.10.11","port":18088,"slots":2}]'
```

```bash
# 签发与 Control 同机，在 A 运行
sudo /opt/moss-server/current/deploy.sh add-worker --role control --node worker-b
sudo ls -l /etc/mosswork/enrollment/outbox/worker-b.tar
sudo cat /etc/mosswork/site.fingerprint
```

`add-worker` 把新节点写入拓扑、签发节点材料，并重载同机运行的 Edge。`--role control` 只要求 Control 角色在本机，适用于 PG 部署在另一台机器的情况。`Registered worker-b` 表示材料已签发。若 Edge 独立部署，此时先执行本节下方的 Edge 重载步骤，再去 B 安装进程，完成注册和续租。

**把材料交给 B。** 用站点批准的 SSH/SFTP 或受保护介质交接 A 的持久 `site.env`、`site.fingerprint` 和 `enrollment/outbox/worker-b.tar`。按独立可信渠道取得的指纹值核对 B 收到的指纹，只向 B 交付它自己的节点包。假设 B 上临时交接目录为当前用户独占的 `$HOME/moss-enrollment`。在 B 已验包的解包目录执行：

```bash
HANDOFF="$HOME/moss-enrollment"
cat "$HANDOFF/site.fingerprint"        # 与 A 运维单独确认的值逐字核对
install -m 0600 "$HANDOFF/site.env" config/site.env
sudo install -d -m 0700 /etc/mosswork /etc/mosswork/enrollment/inbox
sudo install -m 0600 "$HANDOFF/site.fingerprint" /etc/mosswork/site.fingerprint
sudo install -m 0600 "$HANDOFF/worker-b.tar" /etc/mosswork/enrollment/inbox/worker-b.tar
sudo ./deploy.sh --role worker --node worker-b
```

`install -d -m 0700` 创建仅管理员可访问的目录，`install -m 0600` 限制文件读取。`--node` 对应配置中的 ID 及同名签名包。安装器加载应用镜像，校验节点身份和依赖，启动本机 Worker 并等待 Control 租约生效。成功标志是 `Ready: worker worker-b`。重试时保持原节点 ID、原数据盘和原节点材料。

如果 Edge 单独部署，在 B 开始注册前，先在 Edge 机更新 `/etc/mosswork/site.env` 和 `/etc/mosswork/enrollment/inbox/edge.tar`，重新执行 `sudo ./deploy.sh --role edge`。在该机执行以下命令，让运行中的代理载入新 Worker 的来源地址。项目名按 `SITE_ID` 替换。独立 Web 机也要同步持久配置，以便其连接检查覆盖 B。

```sh
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T edge nginx -t
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T edge nginx -s reload
```

在依赖服务就绪后分别进行下列检查。首次安装中断时可在原解包目录用 `./deploy.sh` 执行同一子命令。保留原归档，以便镜像缺失时从原包重新加载。

```sh
# 在原 Worker 机验证本机监听、代次、卷以及到 PG、通信和 Control 的连接
sudo /opt/moss-server/current/deploy.sh check --role worker --node worker-b

# 在 Web 机验证从 Web 到 PG、通信、Control 和所有配置节点的连接
sudo /opt/moss-server/current/deploy.sh check --role web

# 在 Control 机查看 Compose 状态和执行节点的完整 incarnation、租约及状态
sudo /opt/moss-server/current/deploy.sh status
```

Worker 显示 `ready` 后，从员工入口读回原专家的已知文件，再核对新任务的执行节点及文件读写。要看具体服务日志，使用 `sudo docker compose -p moss-office -f /etc/mosswork/compose.json logs --tail 100 worker-b`，将 `office` 和 `worker-b` 替换为本机站点 ID 和服务名。

## 用员工账号验收首笔任务

1. 在已能访问员工入口的电脑上，用浏览器打开 `PUBLIC_URL`。桌面客户端的“服务器地址”也填此完整 URL，保留协议和端口。员工在登录页完成滑块验证。使用内部 CA 的 HTTPS 站点，需让浏览器和原生客户端所用的系统信任库分别信任站点证书链；在两端各登录一次、发送消息，确认能逐步收到回复。
2. 管理员在模型设置中添加现场模型提供商，填写接入端点、凭据、模型 ID，启用模型并给测试员工开通该模型。用员工账号登录，选择“新建专家”，发送一个有明确预期回答的任务。确认能看到回复、重新打开会话仍可看到历史。
3. 在专家工作区新建 `deployment-check.txt`，写入本次验收的唯一标记。重新打开该文件并核对内容。记录员工、专家 ID、任务号、入口 URL 和标记。
4. 若要验收从 A 扩到 B，在扩容前用员工甲完成上述步骤，扩容后先用甲读回同一文件，再用另一名员工创建新专家。为可重复地验证 B，**新建验收站**时可将 A、B 都配置为 `slots=1`。保持甲在 A 的专家沙箱活动，在管理员“高级设置 → 执行节点”确认 A 的沙箱占用为 1/1、B 为 0/1 且就绪，随即让员工乙创建专家。生产站点按实际配置和租约选点，同一员工已有专家的节点享有优先权。

```bash
# 示例的 SITE_ID 为 office。替换 RUN_ID 为实际任务号。
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T control mosswork execution workspaces --node worker-a
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T control mosswork execution workspaces --node worker-b
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T control mosswork execution list --state completed --limit 100
sudo docker compose -p moss-office -f /etc/mosswork/compose.json exec -T control mosswork execution inspect RUN_ID
```

`-p` 选择当前站点的 Compose 项目，`-f` 选择安装器生成的配置。`exec -T control` 在已经运行的 Control 容器里执行命令。`workspaces` 列出专家、节点和工作区卷。`list` 按状态列出任务，按 `agent_id`、`thread_id` 与验收会话匹配，复制该行 `run_id` 给 `inspect`。若超过一页，加 `--after 上页最后一个run_id` 继续查；如任务尚未完成，改查 `running`、`failed` 或 `unknown`。`completed`、员工端收到预期回复且能读回原文件，三项都满足才记为端到端通过。

| 签收记录 | 运维填写 |
| --- | --- |
| 安装版本、整包 SHA-256、日期、执行人 | |
| 各主机、角色、员工入口及 Control 入口 | |
| 单机首笔任务号、专家 ID、节点、读回标记 | |
| 扩容后旧文件读回、新任务号与实际节点（如适用） | |
| 浏览器、桌面客户端及模型服务验证结果 | |

## 中断与 Worker 恢复

普通安装中断后，修复日志中指出的地址、端口或依赖，用原角色、节点和同一版本重跑。提示站点指纹不符、数据库身份不符或原卷缺失时，先核对数据盘挂载，恢复相互匹配的站点目录、数据库和工作区卷。保留原容器、安装记录、凭据和代次文件供安装器核验。

| 现场现象 | 下一步 |
| --- | --- |
| 归档校验失败 | 从交付源重新取得同版本文件和可信摘要，核验通过后再解压。 |
| 某个 IP 或端口不能绑定 | 在报错的主机运行 `ip -4 addr show`、`sudo ss -lntp`、`sudo docker ps --format '{{.Names}} {{.Ports}}'`。确认本机 IP、端口占用者及持久配置。 |
| 镜像标签冲突或磁盘不足 | 根据报错核对镜像 ID、Docker 数据盘和业务数据盘的可用空间。保留其他 Compose 项目的镜像和数据。 |
| Worker 注册失败或 TLS 校验失败 | 在执行机检查所用节点包、指纹、配置及到 Control 的网络；在 Edge 检查 Worker 来源 IP、证书 SAN 和有效期。内部 CA 核对签发机的 `control-ca.pem`。 |
| 任务无法完成、节点仍为 ready | 先核对员工的模型授权与 Worker 到模型端点的可达性，再按任务号运行 `execution inspect`，结合该节点容器日志排查。 |

主机重启后，控制面容器遵循 `unless-stopped` 重启策略。Worker 配置为 `restart: "no"`，需要在原 Worker 机核对旧代次后再启动。专家工作区默认保存在其所属 Worker 的原卷。加入另一台 Worker 可以接收新专家；原机永久损坏时，保留原归属记录，按站点备份恢复数据和身份，再单独处理需要迁移的专家。

出现 `recovery_required` 时，在**原 Worker 主机**使用本机 Compose 项目。下例使用 Bash，站点为 office，节点为 worker-b。先查询节点，复制该节点数据库记录中完整的 `incarnation`，包括冒号后的各段。

```bash
node=worker-b
compose=(sudo docker compose -p moss-office -f /etc/mosswork/compose.json)
"${compose[@]}" run --rm --no-deps -T "$node" mosswork execution nodes
read -r -p '粘贴该节点完整 incarnation: ' generation
```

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

从本次要运行的版本包目录执行恢复命令。脚本调用 `confirm-stop` 核对旧 Worker 与子容器的 Docker 停止证据，通过后再替换代次、启动并检查就绪。若原容器缺失或证据不符，保留现状并核对原机备份。对于状态为 `unknown` 的任务，在同一 Compose 环境执行 `mosswork execution inspect RUN_ID`，按原操作号核对外部结果。

```bash
sudo ./deploy.sh recover-worker --node "$node" --incarnation "$generation"
sudo ./deploy.sh check --role worker --node "$node"
```
