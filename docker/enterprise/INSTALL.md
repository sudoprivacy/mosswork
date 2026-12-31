# moss-server 镜像部署

发布版可在 `deployment.env` 设置 `MOSSWORK_SANDBOX_NETWORK=bridge`。默认 `none` 断网。默认桥可能访问内网并允许数据外发，变更需停机重建。见[专家沙箱联网](README.md#专家沙箱联网)。

Web、Control 与独立 Worker 的离线部署包、凭据配置和启动步骤见[三层多机部署手册](MULTIHOST.md)。

服务端通过 Docker Compose 运行 moss-server、通信服务和 PostgreSQL。客户端名称为 **mosswork**。安装器将同版本的 macOS ARM64 DMG 和 Windows x64 EXE 部署到服务端文件系统。服务端为首次安装提供原生安装包，为自动更新提供 ZIP。员工从内网登录页下载完整安装包，桌面客户端也从当前连接的服务端检查和下载更新。

## 客户端默认服务器地址

在部署目录的 `.env` 中设置员工可访问的服务端根地址，例如：

```dotenv
MOSSWORK_COMPANY_URL=https://ai.example.com/
```

首次部署前可编辑部署包中的 `.env`。已有实例修改安装目录中的 `.env` 后，运行 `sudo bash /opt/moss-server/start.sh` 重新载入容器配置。员工在登录页下载对应平台的安装包。Windows 保留下载文件名，直接运行 EXE 并确认企业地址。macOS 保留下载文件名，打开 DMG 并双击「安装 mosswork」，确认显示的企业地址。两种下载文件名均支持最多 168 个 UTF-8 字节的服务器地址，超出时请使用较短的企业域名。下次打开客户端即可登录。地址留空或省略时，安装入口沿用客户端默认地址。修改服务端配置后，请下载新包以取得新地址。

## 私有客户端发行源

企业 Compose 默认使用 `MOSSWORK_DESKTOP_UPDATE_SOURCE=local`。服务端从 `MOSSWORK_HOME/desktop-clients` 读取与自身版本匹配的原生安装包，并根据当前地址生成 ZIP 和 SHA-256 更新清单。缺少本地清单时客户端显示暂无可用更新。选择 `MOSSWORK_DESKTOP_UPDATE_SOURCE=cos` 时，自动更新仅提供 COS 此前已发布的客户端。登录页提供本地安装包。

可通过 `MOSSWORK_ENTERPRISE_RELEASE_SOURCE` 指定容器内的其他发行目录。将文件放到该目录或挂载为只读。自备发行文件时，将对应版本的 Windows EXE 和 macOS DMG 放在同一目录。

## 一键安装

准备 Linux amd64 主机、Docker Engine、支持 `up --wait` 的 Compose v2、Bash、tar 和 sha256sum。在线安装还需要 curl 和 GitHub Releases 下载访问；离线安装使用提前复制的附件，无需 curl。服务端、通信服务和 PostgreSQL 镜像均包含在发行包中。默认安装在 `/opt/moss-server`，监听 `0.0.0.0:8088`。

安装最新正式版：

```sh
curl -fsSL https://github.com/sudoprivacy/mosswork/releases/latest/download/install-moss-server.sh | sudo bash
```

预发布版本不进入 GitHub 的 `latest` 入口。从对应 Release 复制带 tag 的命令，例如：

```sh
curl -fsSL https://github.com/sudoprivacy/mosswork/releases/download/v0.0.7/install-moss-server.sh | sudo bash
```

自定义目录、监听地址和端口：

```sh
curl -fsSL https://github.com/sudoprivacy/mosswork/releases/latest/download/install-moss-server.sh |
  sudo bash -s -- --install-dir /srv/moss-server --bind 127.0.0.1 --port 8088
```

在线安装按主机架构下载部署包与镜像包，并下载校验清单中列出的客户端更新归档。安装器校验所有下载归档的 SHA-256。`mosswork-client-updates-<tag>.tar.gz` 内含同版本的 Windows 和 macOS 安装包各一份。安装器通过 `docker load` 导入镜像，生成数据库密码和通信密钥，执行迁移、创建首个管理员，并等待服务健康。脚本只需 shell 工具和 Docker。初始凭据只写入权限为 `0600` 的文件：

```sh
sudo cat /opt/moss-server/initial-admin.json
```

### 启用资源监控

单机安装包默认启用资源监控。首次安装执行常规安装命令，已有站点使用 `--upgrade` 升级，沿用现有 `.env`。Linux amd64 服务端镜像包包含 Prometheus、node_exporter 和 cAdvisor，安装器自动生成抓取凭据。打开 **管理 → 资源监控** 查看数据。详见[企业资源监控](MONITORING.md)。

### Enterprise 统一登录

Enterprise 默认端口为 8780。浏览器从 Enterprise 跳到 moss-server 授权，再返回 Enterprise 的 `/auth/callback`。两个地址都需要浏览器可达。安装器生成密钥，回调由两个服务按同一规则生成。

| 访问方式 | 最少配置 |
| --- | --- |
| 内网 HTTP 首装 | 传入 `--bind 192.168.1.10`，替换为本机私网 IPv4 地址。监听 `0.0.0.0` 时在 `.env` 设置 `MOSSWORK_ENTERPRISE_LAN_HOST=192.168.1.10`。 |
| 同一主机 HTTPS | 设置 `MOSSWORK_COMPANY_URL=https://ai.example.com`，控制台默认使用 `https://ai.example.com:8780`。 |
| 反向代理对外端口与映射端口不同 | 在同主机配置上增加 `MOSSWORK_ENTERPRISE_PORT=18780` 和 `MOSSWORK_ENTERPRISE_PUBLIC_PORT=8780`，代理将 HTTPS 8780 转到 HTTP 18780。 |
| 独立域名 | 设置 `MOSSWORK_COMPANY_URL` 和 `MOSSWORK_ENTERPRISE_ORIGIN=https://console.example.com`。后者覆盖自动推导的地址。 |

HTTPS 需要自行配置证书和反向代理。代理与服务同机、两个入口都经代理时可设置 `MOSSWORK_BIND_ADDRESS=127.0.0.1`。换域名或 IP 后更新安装目录的 `.env` 和代理，清除失效的 `MOSSWORK_ENTERPRISE_CALLBACK`、`MOSSWORK_ENTERPRISE_ORIGIN` 和 `MOSSWORK_ENTERPRISE_LAN_HOST` 覆盖项，执行 `start.sh`。升级保留这些设置。备份时保留 `.env`、共享 PostgreSQL 数据和 Compose 的 `enterprise_workspaces` 卷。

打开 `http://服务器IP:8088` 登录，修改初始密码、配置模型并给员工授权。外网访问应配置受信任的 HTTPS 入口；使用反向代理时可绑定 `127.0.0.1`。数据库和通信端口不对宿主开放。应用会挂载本机 Docker socket，以创建隔离工作区。

## 文件与运维

| 路径 | 内容 |
| --- | --- |
| `/opt/moss-server/.env` | 镜像版本、端口和私有配置；`deployment.env` 是兼容链接 |
| `/opt/moss-server/docker-compose.yml` | 可直接使用的 Compose 文件 |
| `/opt/moss-server/start.sh`、`stop.sh` | 已部署实例的日常启停，分别执行 Compose `up` 和 `down` |
| `/opt/moss-server/deploy.sh` | 首次部署和升级 |
| `<MOSSWORK_DATA_ROOT>/desktop-clients/` | 发行安装器部署的客户端文件，容器只读挂载到 `/data/.mosswork/desktop-clients` |
| `/opt/moss-server/data/` | 数据库、应用数据、媒体和通信密钥 |
| `/opt/moss-server/current/` | 最近一次成功启动版本的 Compose、监控启用状态和部署工具 |
| `/opt/moss-server/releases/<tag>/` | 各版本部署文件 |

检查状态、查看日志：

```sh
sudo docker compose -p moss-server --env-file /opt/moss-server/deployment.env \
  -f /opt/moss-server/current/compose.release.yml ps
sudo docker compose -p moss-server --env-file /opt/moss-server/deployment.env \
  -f /opt/moss-server/current/compose.release.yml logs --tail 100 moss-server
curl -fsS http://127.0.0.1:8088/api/health/ready
```

首次安装中断时，可用同一版本重新执行安装命令。已生成的密码、密钥和数据会保留；数据库已有用户时不会再次创建管理员。初始化文件记录的是初始密码，用户修改密码后不会更新此文件。

实例部署完成后，可以用以下命令启动服务或移除容器并保留数据。

```sh
sudo bash /opt/moss-server/start.sh
sudo bash /opt/moss-server/stop.sh
```

## 复制为另一个环境

将同一 Release 的部署包解压到新目录，编辑其中的 `.env`，将 `MOSSWORK_PROJECT_NAME` 和 `MOSSWORK_PORT` 改成未占用的项目名和端口。`MOSSWORK_DATA_ROOT` 留空时自动创建该目录内的 `data/`，也可指定独立的绝对路径。两个客户端安装包位于解压目录下的 `moss-server/desktop-clients/`。镜像导入后，在解压出的 `moss-server/` 目录执行部署命令，将示例中的版本替换为部署包的版本。

```sh
sudo bash deploy.sh --version v0.0.7 --install-dir "$PWD"
```

已有环境也可在停止服务后复制整个目录，再修改副本 `.env` 的项目名、端口和 `MOSSWORK_DATA_ROOT`（改为副本的数据目录绝对路径），然后用副本的 `start.sh` 启动。副本会保留原账号和资料，两个环境各自使用独立的数据目录。

## 升级与备份

先停止接收任务，等待本机与隔离工作区任务结束，再停止整套服务并备份。以下命令使用默认目录；自定义安装时替换对应路径。

```sh
sudo install -d -m 700 /srv/moss-server-backups
sudo bash /opt/moss-server/stop.sh
sudo tar -C /opt -czf "/srv/moss-server-backups/moss-server-$(date +%Y%m%d-%H%M%S).tar.gz" moss-server
sudo bash /opt/moss-server/start.sh
```

从目标 Release 下载脚本并传入 `--upgrade`。例如安装最新正式版：

```sh
curl -fsSL https://github.com/sudoprivacy/mosswork/releases/latest/download/install-moss-server.sh |
  sudo bash -s -- --upgrade
```

升级保留数据和密钥，先下载、校验并导入镜像，再停止应用和通信服务、执行迁移并启动新版本。已有智能体较多时，恢复运行状态可能需要数分钟。安装器最多等待 20 分钟，健康检查一通过便更新 `deployment.env` 和 `current`。失败时保留现场检查日志；数据库迁移可能已经执行，不能只切换旧镜像来回退。需要恢复时，在隔离主机上恢复完整备份并使用对应旧镜像验证，再切换入口。

Release 提供 `moss-server-images-<tag>-linux-amd64.tar.gz`，包含 `moss-server:<version>`、`moss-enterprise:<version>`、`moss-server-im:<version>` 及三种监控镜像。PostgreSQL 位于同版 `moss-server-postgres-<tag>-linux-amd64.tar.gz`。服务端仅支持 Linux amd64。`moss-server-linux-amd64-images.json` 记录镜像 ID、标签及架构，`SHA256SUMS.txt` 记录附件摘要。Compose 使用本地已导入的镜像。源码部署与更细的资源规划见[企业部署与恢复](README.md)。

## 离线安装与本地镜像

将同一 Release 的 `install-moss-server.sh`、部署包、amd64 应用镜像包、PostgreSQL 镜像包及 `SHA256SUMS.txt` 提前复制到 Linux amd64 服务器，例如 `/srv/moss-server-release`。再将客户端归档 `mosswork-client-updates-<tag>.tar.gz` 复制到同一目录。0.0.13 客户端首次迁移到此格式时，从登录页手动安装一次。进入该目录执行离线安装：

```sh
cd /srv/moss-server-release
sudo bash install-moss-server.sh --offline
```

安装器会自动启动服务。附件目录只存放下载文件，实际安装目录默认为 `/opt/moss-server`；日常启动、停止使用安装目录中的 `start.sh` 和 `stop.sh`。也可以从其他目录指定附件路径：

```sh
sudo bash /srv/moss-server-release/install-moss-server.sh \
  --offline-dir /srv/moss-server-release --version v0.0.7
```

分支构建在同一次 Actions 运行中提供五个下载项。将所需 ZIP 解压到同一目录。scripts 含安装入口和 `SHA256SUMS.txt`，deploy 含部署配置，images 含三个业务镜像，postgres 含 PostgreSQL 镜像，clients 含 Windows 和 macOS 安装器。

| 操作 | 所需下载项 | 安装参数 |
| --- | --- | --- |
| 全新离线安装 | scripts、deploy、images、postgres、clients | `--offline` |
| 升级现有安装 | scripts、deploy、images、clients。现场 Docker 缺少 Linux amd64 的 `postgres:17.11-bookworm` 镜像时还需下载 postgres | `--offline --upgrade --install-dir /实际安装目录` |

`--offline` 表示使用当前工作目录，`--local-dir PATH` 与 `--offline-dir PATH` 等价。安装器直接读取本地文件，校验后导入镜像，不下载附件、不查询 GitHub 最新版本，也不会将大镜像包复制到临时目录。源文件会保留，缺文件或校验失败直接报错，不转为在线下载。源码脚本未指定版本时，只在目录内有唯一部署包时推断版本；有多个版本时必须传 `--version`。

如果 Docker 中已经加载了对应版本的 moss-server、moss-enterprise、moss-server-im 和 PostgreSQL 镜像，可以省略镜像包。部署脚本会检查本地四个镜像，缺少时会报错。目录中仍有镜像包时会校验并重新导入。

离线安装同样支持 `--install-dir`、`--port`、`--bind`、`--socket` 和 `--upgrade`，例如：

```sh
sudo bash install-moss-server.sh --offline-dir /srv/moss-server-release \
  --version v0.0.7 --install-dir /srv/moss-server --port 18088
```

### 手动导入

也可以直接执行以下手动步骤。镜像已加载时省略 `docker image load`：

```sh
sha256sum --check --ignore-missing SHA256SUMS.txt
sudo docker image load --input moss-server-images-v0.0.20-linux-amd64.tar.gz
sudo docker image load --input moss-server-postgres-v0.0.20-linux-amd64.tar.gz
tar -xzf moss-server-deploy-v0.0.20.tar.gz
tar -xzf mosswork-client-updates-v0.0.20.tar.gz
sudo bash moss-server/deploy.sh --version v0.0.20
```

导入和启动阶段不需要镜像仓库访问权限。镜像包较大，下载和导入前应预留临时文件与 Docker 镜像的磁盘空间。
