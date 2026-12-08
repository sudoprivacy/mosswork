# moss-server 离线安装与扩容

目标机使用 Linux amd64、Docker Engine、Docker Compose v2，以及 Bash、tar、gzip、sha256sum、flock 和 GNU coreutils。Worker 使用本机 Docker socket，要求 Docker 支持内存及 swap 限额。在每台目标机检查平台、Compose 和数据盘挂载。

```sh
sudo docker info --format '{{.OSType}}/{{.Architecture}} memory={{.MemoryLimit}} swap={{.SwapLimit}}'
sudo docker compose version
df -h /srv
ip -4 addr show
```

## 准备站点和监听地址

在联网交付机可用 `bash fetch-bundle.sh --tag "$TAG" --output ./delivery` 取得完整包，`TAG` 填含 `v` 的发行标签。把归档和经独立渠道核对的整包摘要送到目标机。在归档所在目录执行下列命令，将 `VERSION` 换成完整标签。

```sh
sha256sum -c moss-server-VERSION-linux-amd64.tar.gz.sha256
tar -xzf moss-server-VERSION-linux-amd64.tar.gz
cd moss-server-VERSION-linux-amd64
cp config/site.env.example config/site.env
vi config/site.env
```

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

## 首装与角色拆分

单机在解包目录执行下列命令。成功后从 Control 机的 `/etc/mosswork/initial-admin` 领取首次凭据，在员工入口登录并修改密码。

```sh
sudo ./deploy.sh --role all-in-one --node worker-a
sudo /opt/moss-server/current/deploy.sh status
```

需要分步初始化时，首次执行 `sudo ./deploy.sh --role all-in-one --node worker-a --defer-init`，看到 `waiting_init` 后在原解包目录执行 `sudo ./init.sh --role all-in-one --node worker-a`。控制面集中、Worker 分机时，控制机执行 `sudo ./deploy.sh --role control-host`，就绪后向每个 Worker 分发材料。

分角色部署时，在唯一签发机执行 `sudo ./init.sh --prepare-site`。通过受保护渠道将 `/etc/mosswork/enrollment/outbox/` 下对应角色或节点的 tar 交给接收机。以 worker-b 为例，在接收机的交接目录执行下列命令。先通过独立可信渠道核对 `site.fingerprint` 的内容。

```sh
sudo install -d -m 0700 /etc/mosswork /etc/mosswork/enrollment/inbox
sudo install -m 0600 site.fingerprint /etc/mosswork/site.fingerprint
sudo install -m 0600 worker-b.tar /etc/mosswork/enrollment/inbox/worker-b.tar
```

各机回到解包目录，按表中顺序操作。接收机使用自己的角色包，如 `control.tar` 或 `pg.tar`。站点签发私钥和整套 outbox 留在签发机。

| 顺序 | 主机 | 包内命令 |
| --- | --- | --- |
| 1 | PG | `sudo ./deploy.sh --role pg` |
| 2 | Control | `sudo ./deploy.sh --role control --defer-init`，随后 `sudo ./init.sh --role control --migrate-only` 完成两库迁移 |
| 3 | 通信 | `sudo ./deploy.sh --role communication` |
| 4 | Control | `sudo ./init.sh --role control` 完成初始化并启动 Control |
| 5 | Web、Edge | 分别执行 `sudo ./deploy.sh --role web` 和 `sudo ./deploy.sh --role edge` |
| 6 | 各 Worker | `sudo ./deploy.sh --role worker --node worker-b`，节点名按本机材料填写 |

## 扩容与就绪检查

签发与控制面同机时，在该机 `/etc/mosswork/site.env` 的 `WORKERS` 数组末尾追加 worker-b，保留已有节点的顺序、地址和容量。运行 `sudo /opt/moss-server/current/deploy.sh add-worker --node worker-b`。它签发新材料、登记节点并重载本机运行中的 Edge。把更新后的站点配置和 `worker-b.tar` 交给新执行机，按上节安装指纹及节点包，再运行 `sudo ./deploy.sh --role worker --node worker-b`。

如果 Edge 单独部署，给 Edge 机分发更新后的配置和签名包 `edge.tar`，重新执行 `sudo ./deploy.sh --role edge`。在该机执行以下命令，让运行中的代理载入新 Worker 的来源地址。项目名按 `SITE_ID` 替换。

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

## 中断与 Worker 恢复

普通安装中断后，修复日志中指出的地址、端口或依赖，用原角色、节点和同一版本重跑。提示站点指纹不符、数据库身份不符或原卷缺失时，先核对数据盘挂载，恢复相互匹配的站点目录、数据库和工作区卷。保留原容器、安装记录、凭据和代次文件供安装器核验。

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
# 等在途任务结束后执行
"${compose[@]}" stop "$node"
sudo docker ps -a --no-trunc --filter "label=org.mosswork.node=$node" --filter "label=org.mosswork.incarnation=$generation"
```

从本次要运行的版本包目录执行恢复命令。脚本调用 `confirm-stop` 核对旧 Worker 与子容器的 Docker 停止证据，通过后再替换代次、启动并检查就绪。若原容器缺失或证据不符，保留现状并核对原机备份。对于状态为 `unknown` 的任务，在同一 Compose 环境执行 `mosswork execution inspect RUN_ID`，按原操作号核对外部结果。

```bash
sudo ./deploy.sh recover-worker --node "$node" --incarnation "$generation"
sudo ./deploy.sh check --role worker --node "$node"
```
