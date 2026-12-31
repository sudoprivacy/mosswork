# moss-server 多角色离线部署操作手册

**新站在每台主机解压同一份包，从模板创建并编辑本机 `config/site.env`，执行 `sudo ./start.sh`。** 包内只带模板，不会覆盖已有配置。远端 Worker 和需要领取身份的分机角色在首次启动时按提示输入一次性加入码。

**验证范围。** 三机分角色首装、增加 Worker、单机内置和外部库、单机旧站升级已有实机记录。三机隔离演练覆盖了等待中止、跨批次清理和双库恢复。完整离线包的三机协同升级、带真实工作区卷的整站回退和全部角色组合仍需在隔离副本验证。

<a id="installation-layout"></a>

| 现场情况 | 从这里开始 |
| --- | --- |
| 单机，含 PostgreSQL | [单机内置库](#single) |
| 单机，客户提供两个库 | [单机外部库](#external-pg) |
| 数据库、应用和 Worker 分机 | [三机内置库](#three-hosts) |
| 多机，客户提供两个库 | [多机外部库](#external-multi) |
| 应用角色分别部署 | [按角色拆分](#split) |
| 已上线，增加执行机 | [加入 Worker](#join-worker) |
| 已部署多角色站点，需要换包 | [原地升级](#site-upgrade) |
| 使用 `install-moss-server.sh` 安装的站点 | 继续使用该安装器及其升级命令。不要使用本文的首装或升级命令。 |

<a id="local-config"></a>

## 1. 每台新主机先解压

准备 Linux amd64、Bash、Docker 和 Docker Compose v2。将同一版本的 `.tar.gz` 与 `.tar.gz.sha256` 上传到各角色主机。客户自管数据库的主机无需上传。以下示例假设 `/data` 已存在。在归档目录替换实际版本号后执行。

```bash
PACKAGE=moss-server-vX.Y.Z-linux-amd64
sha256sum -c "$PACKAGE.tar.gz.sha256" &&
  sudo mkdir -m 0755 /data/moss-server &&
  sudo tar -xzf "$PACKAGE.tar.gz" --strip-components=1 -C /data/moss-server
```

**任一步报错就停止。** 目录已存在时先核对安装记录，禁止覆盖解压。新目录创建成功后，进入安装根目录。后续命令都在此处执行，升级除外。

```bash
cd /data/moss-server
sudo ./init.sh
sudoedit config/site.env
```

这里的 `init.sh` 仅在文件不存在时从 `config/site.env.template` 复制一份权限为 `0600` 的配置。已自行创建 `config/site.env` 时可跳过。安装目录用独立绝对路径，允许版本号中的点和加号，不要使用空格、软链接或相对路径段。

按下文选一种部署方式，把尖括号和其中的文字一起换成真实值。每个字段只能写一次，未知字段将报错。未加引号的值中，空白后接 `#` 表示行末注释，密码含这种组合时请用引号包住完整密码。同站所有机器的 `SITE_ID` 必须相同，每台只保留自己需要的凭据。

首次渲染、登记节点或写入数据前可以改正误填的身份。生成安装记录、待完成编排、节点登记请求或数据卷后，保留原 `SITE_ID`、角色、节点名和数据库目标。请勿删记录重试。内置库建好后直接改账号或密码会被拒绝，需恢复原值。

<a id="single"></a>

## 2. 单机内置库

在应用服务器上填写以下配置。`APP_IP` 填本机可达的内网地址，内置库的两组库名、账号和密码都要分别设置。

```dotenv
SITE_ID=office
ROLES=all-in-one
APP_IP=10.0.1.158
PG_PORT=19182
DB_NAME=mosswork
DB_USER=mosswork_app
DB_PASSWORD=<业务库密码>
IM_DB_NAME=mosswork_im
IM_DB_USER=im_app
IM_DB_PASSWORD=<通信库密码>
WORKER_ID=worker-a
```

```bash
sudo ./start.sh
sudo ./status.sh
```

首次启动时 PG 在空数据卷上创建两库和账号，Control 的一次性任务迁移表结构，本机 Worker 自动登记。预期看到 PG、Communication、Control、Web、Edge、worker-a 六个服务健康。直接前往[验收](#accept)。以后修改配置文件里的密码不会修改数据库内的密码。

<a id="customer-pg"></a>
<a id="external-pg"></a>

## 3. 单机外部库

先请 DBA 准备两个专用空库和对应账号。账号需能在 `public` 下创建对象、读写和获取会话锁。新站数据库连接关闭 SSL，仅适用于允许明文数据库连接的受控网络。强制 SSL 的数据库无法按此方式接入。

在应用机填写以下配置。两库的主机、端口、库名和账号按 DBA 提供的实际值填写。

```dotenv
SITE_ID=office
ROLES=app,worker
APP_IP=10.0.1.158
WORKER_ID=worker-a
DB_HOST=10.0.1.159
DB_PORT=5432
DB_NAME=mosswork
DB_USER=mosswork_app
DB_PASSWORD=<业务库密码>
IM_DB_HOST=10.0.1.159
IM_DB_PORT=5432
IM_DB_NAME=mosswork_im
IM_DB_USER=im_app
IM_DB_PASSWORD=<通信库密码>
```

执行 `sudo ./start.sh` 和 `sudo ./status.sh`。Control 负责两库迁移，本机运行四个应用服务和一个 Worker，不启动 PG。直接前往[验收](#accept)。

<a id="three-hosts"></a>

## 4. 三机内置库

### 第一步，在 10.0.1.159 启动 PG

```dotenv
SITE_ID=office
ROLES=pg
PG_PORT=19182
DB_NAME=mosswork
DB_USER=mosswork_app
DB_PASSWORD=<业务库密码>
IM_DB_NAME=mosswork_im
IM_DB_USER=im_app
IM_DB_PASSWORD=<通信库密码>
```

执行 `sudo ./start.sh` 和 `sudo ./status.sh`。确认 PG 健康后再到应用机。脚本会使用应用镜像里的 Python 完成管理工作，数据库机只常驻 PG。

### 第二步，在 10.0.1.158 启动应用

两组账号和密码分别与 159 的配置一致。

```dotenv
SITE_ID=office
ROLES=app
APP_IP=10.0.1.158
PUBLIC_PORT=19180
CONTROL_PORT=19181
DB_HOST=10.0.1.159
DB_PORT=19182
DB_NAME=mosswork
DB_USER=mosswork_app
DB_PASSWORD=<业务库密码>
IM_DB_HOST=10.0.1.159
IM_DB_PORT=19182
IM_DB_NAME=mosswork_im
IM_DB_USER=im_app
IM_DB_PASSWORD=<通信库密码>
```

执行 `sudo ./start.sh` 和 `sudo ./status.sh`。Communication、Control、Web、Edge 就绪后可以登录，此时允许零个 Worker。按[加入 Worker](#join-worker)在 29 启动第一台执行机。

<a id="external-multi"></a>

## 5. 多机外部库

由 DBA 按[外部库要求](#external-pg)准备数据库。直接从[三机示例](#three-hosts)的第二步开始，应用机使用 `ROLES=app`，将两组数据库连接替换为 DBA 提供的值。每台 Worker 只填其中的业务库连接，端口也要换成实际值。客户数据库服务器无需运行任何脚本。

<a id="join-worker"></a>

## 6. 加入 Worker

以下以 10.0.1.29 为例。首次部署和后续扩容的步骤相同。每台新增执行机使用唯一的节点名和实际内网地址，已有服务无须重启。

**在 29 上**按第 1 节准备同版包，编辑 `config/site.env`。以下示例使用 159 上的内置库，接外部库时换成实际业务库连接。

```dotenv
SITE_ID=office
ROLES=worker
WORKER_ID=worker-a
WORKER_IP=10.0.1.29
WORKER_PORT=19186
WORKER_JOIN_URL=https://10.0.1.158:19181
DB_HOST=10.0.1.159
DB_PORT=19182
DB_NAME=mosswork
DB_USER=mosswork_app
DB_PASSWORD=<业务库密码>
SANDBOX_SLOTS=30
TASKS_PER_SANDBOX=1
SANDBOX_MEMORY=256m
```

每个 Worker 默认最多同时运行 30 个工作容器，按需创建。新装和升级时，`config/site.env` 中的 `SANDBOX_SLOTS` 留空或省略均使用 30，填写时以该值为准。按每个容器 256 MiB 计算，30 个容器合计内存上限为 7.5 GiB。请为其他服务预留内存。

**先确认节点入口。** Worker 通过 Edge 访问 Control。应用四角色同机时，默认首次启动自动生成 HTTPS 节点证书。使用自建 CA 时，通过可信渠道把 Edge 的 `tls/control-ca.pem` 放到 Worker 安装目录下的 `tls/control-ca.pem`。只传 CA 公共证书，私钥保留在 Edge。使用系统信任的证书时可省略此步。

若客户明确允许在受控内网明文传输，应用机**首次启动前**和执行机都将 `WORKER_JOIN_URL` 设为 `http://10.0.1.158:19181`。此时无需传证书。HTTP 仅支持私网 IPv4，加入码和节点凭据会明文传输。证书错误时请核对地址和 CA。

**在 Control 机 158 上**执行以下命令，核对站点及返回的接入地址。每台新 Worker 取一个码，30 分钟内有效。

```bash
sudo ./deploy.sh join-code
```

**回到 29 上**启动服务，在隐藏输入提示中只粘贴加入码。不要把码写入配置或命令行。

```bash
sudo ./start.sh
sudo ./status.sh
```

登记成功后保留 `secrets/worker.json`。原节点再次启动会复用身份。新增节点可接收新工作区，已有工作区保留在原节点。

### 纠正、撤销和替换

- 已登记但从未成功注册时，在原执行机纠正地址、端口或资源设置，再运行 `sudo ./start.sh`。保留原节点名、身份及请求记录。若容器已运行，先停止该 Worker。
- 加入码误发时，在 Control 上执行 `sudo ./deploy.sh revoke-join-code` 并按隐藏提示输入未使用的码。不要把码写在命令行。
- 移除已上线的节点时，在执行机运行 `sudo ./stop.sh --role worker`。确认没有工作区归属、在途任务等依赖后，在 Control 执行 `sudo ./deploy.sh remove-worker --node worker-a`。有依赖时先完成迁移和核验，禁止直接删除数据库记录。首次登记后从未注册的空节点也可在 Control 清理。
- 移除会停用原身份并保留历史。替换时用新目录、新节点名和新加入码重复第 6 节。旧工作区不会随加入操作自动迁移。

<a id="split"></a>

## 7. 按角色拆分

`app` 包含 `communication,control,web,edge`。需要拆开时，用英文逗号组合本机 `ROLES`，各机填写所选角色需要的全部字段。业务库使用 `DB_*`，通信库使用 `IM_DB_*`。

| 角色 | 数据库 | 其他配置 |
| --- | --- | --- |
| `control` | 两库 | `CONTROL_ENDPOINT`、`IM_ENDPOINT`、`PUBLIC_URL`、`WORKER_JOIN_URL` |
| `communication` | 通信库 | `IM_ENDPOINT`，使用加入码时还需 `CONTROL_ENDPOINT` |
| `web` | 业务库 | `WEB_ENDPOINT`、`CONTROL_ENDPOINT`、`IM_ENDPOINT`、`PUBLIC_URL` |
| `edge` | 无 | `PUBLIC_URL`、`WORKER_JOIN_URL`、`CONTROL_ENDPOINT`，手动分流时填写 Web 地址 |
| `worker` | 业务库 | `WORKER_ID`、`WORKER_IP`、`WORKER_PORT`、`WORKER_JOIN_URL` |

`*_ENDPOINT` 填实际私网 IPv4 和端口，如 `10.0.1.158:18081`。Control、Web、通信服务默认分别使用 18081、18080、8090。`APP_IP` 只推导本机服务地址，异机服务需显式填写对应端点。单独部署 Edge 时，其他使用入口的主机需按表填写完整 URL。独立 Worker 必须填写自己的 `WORKER_IP` 和 Edge 的 `WORKER_JOIN_URL`。

### 首次领取身份

新站由 Control 在准备本机配置时生成 `secrets/im-identity`。独立 Web 或通信服务可以用一次性加入码领取，也可以在首次启动前安全预置同一份密钥（至少 32 字符，权限 `0600`）。已安装站点继续使用原密钥，丢失时请恢复原文件。数据库连接仍由各机管理员填写。

先启动数据库和 Control。新机执行 `sudo ./start.sh`，缺少身份时按提示在 Control 主机选择以下一条命令。每台机器单独申请，在新机隐藏输入提示中粘贴加入码。后续启动复用本机身份。

```bash
sudo ./deploy.sh join-code --role web
sudo ./deploy.sh join-code --role communication
sudo ./deploy.sh join-code --role edge
```

每个码仅供指定站点和角色领取一次，30 分钟有效。未用的码可用 `sudo ./deploy.sh revoke-join-code` 撤销。若领取后写入失败，请重新申请。请勿把码写入配置、命令行或聊天记录。上述角色通过内网 `CONTROL_ENDPOINT` 直连 Control。只有单独启用自动发现且本机未部署 Web、Control、通信服务的 Edge 需要领取只读凭据。Worker 仍按第 6 节经 `WORKER_JOIN_URL` 接入。

Edge 和 Control 同机时可以自动生成节点入口证书。分机且使用 HTTPS 时，提前在 Edge 准备匹配的 `tls/control-cert.pem` 和 `tls/control-key.pem`。员工入口使用 HTTPS 时还要准备 `tls/public-cert.pem` 和 `tls/public-key.pem`。

若内置 PG 与需要领码的角色同机，先在这台机器上执行 `sudo ./start.sh`。脚本会先启动 PG，再等待输入加入码。此时去另一台机器启动 Control，申请对应的加入码后回到 PG 主机继续。中途退出可在原目录重跑，保留原有配置和身份文件。

Control 和通信就绪后再启动独立 Web。Worker 与 Control 同机时自动取码，仍需 Edge 可达。通信机最多等待迁移 180 秒，超时后在迁移完成时重跑。

### 自动发现 Web

对于使用本机配置的站点，Edge 不运行 Web 时，省略 `WEB_ENDPOINT` 和 `WEB_ENDPOINTS` 即启用自动发现。Edge 与 Web 同机时，保留本机 `WEB_ENDPOINT`，增加 `WEB_DISCOVERY=auto`，删除手工列表 `WEB_ENDPOINTS`。在已有 Edge 上切换模式执行 `sudo ./start.sh --role edge`。同机单 Web 站点不启用自动发现时仍按原地址转发。

例如 159 运行 PG，29 配置 `ROLES=communication,control,edge,worker` 并省略两个 Web 地址字段。先启动 159 和 29。158、160 分别设置 `ROLES=web`、本站业务库连接、相同的 `PUBLIC_URL`、`IM_ENDPOINT` 和 `CONTROL_ENDPOINT`，每台只填自己的 `WEB_ENDPOINT`。分别领取 Web 加入码后，确认两台都在「应用设置 → 执行节点」中就绪。无需再修改 29 的配置。

Edge 约每 5 秒向 Control 获取一次就绪且租约有效的 Web 名单。地址变化时校验并重载 Nginx。尚无 Web 或有效名单为空时，员工入口返回 503，节点入口仍可使用。Control 暂时不可达时继续使用上次有效的名单，需要 Control 的业务仍会受影响。关停 Web 后等待名单刷新，异常停机时需要等待租约过期。永久移除节点和整站升级仍需核对登记名单。

### 手动指定多台 Web

原单体继续使用原安装器。单 Web 站点保留 `WEB_ENDPOINT` 即可。一个站点只运行一个 Control。第二个 Control 连接同一业务库时会拒绝启动。Control 中断时，即使 Web 进程存活，需要 Control 的请求也会失败。

1. 首次扩容前先将原站升级到同一版本。在新主机使用相同的安装包，按上表设置 `ROLES=web`。沿用相同的站点名、业务库、通信身份、员工入口、通信地址和 Control 地址。每台 Web 的 `WEB_ENDPOINT` 填本机独有的内网地址和端口。确认它能直连每台 Worker。
2. 在新机执行 `sudo ./start.sh`，从 Edge 机访问新 Web 的 `/api/health/ready`，确认返回 HTTP 200。在「应用设置 → 执行节点」核对 Web 地址、租约和本次启动代次。
3. 仅在 Edge 主机的 `config/site.env` 中添加以下配置，列出所有接收新请求的 Web。若与 Web 同机，保留原来的 `WEB_ENDPOINT`。旧签发站点保留原签发字段。

```dotenv
WEB_ENDPOINTS=10.0.1.158:18080,10.0.1.160:18080
```

4. 在 Edge 机执行 `sudo ./start.sh --role edge`。Nginx 按当前连接数分流。连接失败的节点会暂时退出分流，10 秒后可再次尝试。已建立的 WebSocket 或流式请求无法迁移到另一台 Web。连接中断时需要客户端重连。
5. 排空时从列表去掉目标地址，保留至少一个健康地址，重载 Edge，等待原连接结束，再在目标机执行 `sudo ./stop.sh --role web`。同地址重新启动会产生新代次。异常关机后需等旧租约失效。
6. 永久移除时在 Control 机执行 `sudo ./status.sh`，核对完整节点名和最后代次。以下命令以站点 `office` 为例，替换容器名、地址和代次。单纯重启无需移除。

```bash
sudo docker exec moss-office-control-1 mosswork execution remove-web --node web@10.0.1.160:18080 --incarnation <最后代次>
```

整站升级按批次开始时的登记名单逐台等待 Web，包括已经停止但未移除的节点。地址变更前先移除旧登记。升级期间不要增减节点或修改入口。回到原单 Web 配置时，先确认 `WEB_ENDPOINT` 指向保留的实例，再删除 `WEB_ENDPOINTS` 并重载 Edge。

动态 Worker 领码后尚未首次启动时，升级会核实加入记录、历史任务和资源归属。确认从未上线且没有任何归属的节点保留登记，在升级完成或中止前暂停首次接入。升级后用同版本安装包和原身份启动。已运行过的节点仍需原机参与升级并提交停止证明。

<a id="accept"></a>

## 8. 验收和日常运维

各机执行 `sudo ./status.sh` 核对服务。示例员工入口为 `http://10.0.1.158:19180`。首次登录凭据在 Control 机 `initial-admin`，请限制访问并及时改密。在「应用设置 → 执行节点」核对节点地址、状态及容量，再执行一条专家任务。

| 目的 | 在目标主机执行 |
| --- | --- |
| 查看选项 | `./start.sh --help`、`./deploy.sh join-code --help`，其他入口也支持 `--help` |
| 启动或停止本机服务 | `sudo ./start.sh` 或 `sudo ./stop.sh` |
| 恢复丢失的镜像校验记录 | `sudo ./verify.sh`，日常启动无需单独运行 |

重复运行 `sudo ./start.sh` 时，若配置、安装记录和容器运行状态均与上次就绪时一致，脚本直接返回。服务停止、容器重建、上次安装中断或配置变化时会重新检查。请勿在原安装目录覆盖解压新版本，版本冲突时从独立新包目录按第 9 节升级。

<a id="worker-resources"></a>

### 专家沙箱联网

新站和已升级的签发站都在每台执行主机的 `config/site.env` 设置 `MOSSWORK_SANDBOX_NETWORK=bridge`。默认值 `none` 保持断网。空白值等同于默认值，忽略首尾空白和大小写，其他值无效。此设置适用于所有普通专家及其执行的脚本、技能和定时任务。只读辅助、卷初始化和迁移沙箱仍断网。不要编辑自动生成的 Compose 文件。

启用前确认默认桥的可达范围。它可能访问宿主机、内网、云元数据及同桥其他容器，脚本和第三方依赖可外发可读文件、环境变量及凭据。建议将执行节点与敏感服务分离。网络连通性仍取决于节点 DNS、路由和防火墙。

1. 按站点备份流程备份配置、数据库和工作区卷。先在默认断网下升级所有执行节点并核对旧工作区，禁止混用不支持本键的 Worker。
2. 进入维护窗口，暂停接单和定时派发，排空任务和工作区读写。在每台执行主机执行 `sudo ./stop.sh --role worker`。核对原节点、代次、所属正式容器与初始化助手均已停止，确认预留已正常释放。遇到超时、节点失联、卷缺失或状态不明时中止并对账，禁止强删、补空卷或清空预算。
3. 统一修改配置，执行 `sudo ./start.sh --role worker` 重新生成配置并重建 Worker。仅重启容器无法更新环境。检查启动日志中的节点、版本和 `network`，核对普通专家的实际网络、原卷文件和单一写入者。通过专家 `execute` 实测 DNS、校验证书的 HTTPS GET 和 POST，全部一致后恢复派发。新加入或迁入节点也须通过这些检查。
4. 回滚时按同样流程改回 `none`，核实旧联网进程均已停止，按域名和已知 IP 验证断网，复核卷和预算。降级到旧解析器前从 `config/site.env` 移除新键，配套恢复旧镜像与模板。持久文件保留，临时文件与进程状态不保证保留，已经外发的数据无法撤回。

### 调整 Worker 配额

本节适用于以本机配置安装的 Worker，以及已经完成升级的旧签发站点。旧签发站点升级时会自动把原配置转换为 `config/site.env`，不需要运维手工修改配置。原签发凭据保存在 `.runtime/issued.env`，实际运行配置由 `.runtime/.env` 管理。升级后只有 Worker 资源字段可以通过 `config/site.env` 调整，身份、地址、数据库和签发字段必须保持原值。

在执行机运行 `sudo ./stop.sh --role worker`，编辑 `config/site.env` 的 `SANDBOX_SLOTS`、`TASKS_PER_SANDBOX`、`SANDBOX_MEMORY`、`SANDBOX_CPUS` 或 `SANDBOX_PIDS_LIMIT`。保持节点名不变，执行 `sudo ./start.sh --role worker`，在 Control 核对容量。

### 中断与 Worker 恢复

首装中断先处理报错，再在原目录用原配置重跑。若提示 `recovery_required`，保留原容器、卷和凭据，按提示检查节点代次、任务和停止证明。不要删除安装记录或用新加入码覆盖原节点。

若首包损坏，重新获取相同版本和摘要的完整包，校验后在独立目录解压，恢复损坏的程序文件，保留原配置、身份、安装记录和数据。如果交付包本身有缺陷，需要换包，先确认是否已初始化数据库或登记节点。仅在确认无站点数据、无登记且无服务运行时，才能在新目录重新首装。已有数据时保留现场并按原版本恢复，再执行整站升级。不要删除 `.install-version` 绕过版本检查。

<a id="upgrade-backup"></a>
<a id="site-upgrade"></a>

## 9. 已有多角色站点原地升级

1. 将同一批新包和摘要上传到各角色主机，校验后解压到**独立临时目录**。保留原安装目录和数据卷。下面两条升级命令均在新包解压目录执行。原安装目录不是 `/data/moss-server` 时，给两条命令都加 `--install-dir 原安装目录`。
2. 各机先运行 `sudo ./upgrade.sh --site --preflight`。核对备份分区容量后关闭外部写入，保持 PG 可用，无需提前运行 `stop.sh`。内置库由升级器备份。外部库此时只通知 DBA 待命，等第 4 步提示后再备份。
3. 在各角色主机分别运行 `sudo ./upgrade.sh --site`。多机请在不同终端陆续发起，**不要等上一台执行完成**。每台只运行一次。升级器协调排空、备份和恢复，Control 负责迁移两库，原 Worker 保留身份。
4. **仅外部数据库**需要 DBA 在 Control 显示“所有主机已停写”后备份两库，保留 `public.moss_offline_upgrade_sync`。核验成功后，在 Control 原站点目录按提示执行 `sudo touch upgrade-backups/实际批次号/dba-confirmed`。不要提前创建确认文件。等待超过一小时后，用原包和原批次续跑已退出的主机。
5. 全部报告 `Ready` 后回到各自原安装目录执行 `sudo ./status.sh`，核对版本、节点和配额。用原账号检查旧会话、附件和工作区，验证新任务后再开放流量。

中断时查看原站点的 `.upgrade.log` 和 `.upgrade-state`，修复后使用同一新包续跑。保留 `upgrade-backups/`、两个库及数据卷的同批次恢复点。迁移后回退需一起恢复匹配的程序、配置、两库和卷。

预检按各机 `upgrade-backups` 所在分区估算本机配置、角色数据、工作区卷和 Control 上内置两库的备份空间，同盘计入待加载镜像，并预留 1 GiB。预检后数据增长、外部对象存储下载及其他进程占用可能超出估算，请另留余量。排空后若备份因磁盘不足失败，先扩容或清理无关文件，保留本批次目录，用同一包和编号续跑。

**旧站升级不需要修改配置文件。** 在新包解压目录直接执行上面的 `upgrade.sh --site --preflight` 和 `upgrade.sh --site` 即可。升级器会保留原身份、连接策略和凭据来源，将可编辑配置写入 `config/site.env`，把旧签发配置和内部运行文件保存到 `.runtime/`。升级完成后日常使用原安装目录中的 `start.sh`、`stop.sh` 和 `status.sh`。仍在维护原版本时查阅[旧版多角色站点运维参考](旧版签发运维.md)。

### 中止等待和整站回退

以下清理命令均在原升级包解压目录运行。先从安装目录的 `.upgrade-backup` 查到第二列的实际批次号，替换下列命令的 `原批次`。自定义路径加 `--install-dir 原安装目录`。先操作 Control，再操作参与该批次的其他主机。

非 Control 机器正在等待时不能单独中止。若 Control 尚未加入，核对批次后在 Control 发起同批次升级，或等本机等待超时（最多一小时）再清理。若某台机器填错编号、Control 正在等待另一批次，先按第 1 步在 Control 中止其等待，再用各机自己的编号清理，最后统一换新编号重试。已经停服时不可使用此办法。

1. **只在等待各机加入、尚未开始停服时**，可运行 `sudo ./upgrade.sh --site --abort --backup-id 原批次`。等其他机器的等待进程退出后，在各机重复该命令。若 Control 已发起下一批次，落后的机器仍可清理已中止的原批次，再加入新批次。已停服但备份尚未完成时，请用原包续跑。
2. **停服后确需回退时**，先封闭所有写入，确认升级进程已退出。保留每台机器的 `.upgrade-state`、`.upgrade-backup`、日志和 `upgrade-backups/原批次/`。核对各机 `files/` 下文件、数据和卷备份的摘要，以及 Control 上的 `databases/` 备份或 DBA 恢复点。
3. 在隔离环境恢复同一停写点的业务库、通信库和对象数据。内置库从 Control 的 `databases/app.dump` 和 `databases/im.dump` 分别完整恢复。优先使用空库。原库恢复时先备份现场，确认目标库和账号后在各库使用 `pg_restore --clean --if-exists --exit-on-error --single-transaction -d 目标库 对应备份文件`，另行核对新版本新增的对象。外部库请 DBA 恢复上述停写窗口的两库备份。两库都要恢复本批次的同步表，禁止手动删表或修改阶段。核对站点、账号、关键记录后，各机恢复原程序、版本入口、配置及凭据、媒体、数据目录和工作区卷，保留原权限及卷名。确保数据库可达，应用继续停写。
4. **仅在尚未进入版本激活阶段且上述恢复已完成时**，执行 `sudo ./upgrade.sh --site --finish-rollback --backup-id 原批次`。此命令只清理同一批次的升级记录，不负责还原数据。已进入 `activate`、原记录缺失或批次不匹配时不要手动删锁，按整站恢复预案处理。
5. 在原安装目录恢复服务，核对版本、账号、旧消息、附件及工作区后再开放入口。再次升级请为各机指定相同的新编号，如 `sudo ./upgrade.sh --site --backup-id retry-02`，保留原备份。

<a id="monolith"></a>
<a id="多-worker-站点逐节点交付插件"></a>

历史专项操作见[旧单体迁移](旧版签发运维.md#monolith)和[多节点插件交付](旧版签发运维.md#多-worker-站点逐节点交付插件)。网络方向和端口见[架构说明](架构说明.md)。
