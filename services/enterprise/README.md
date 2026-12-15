# 企业智能体控制台

企业管理员在独立的 Enterprise 页面创建、试跑和发布智能体。员工使用 mosswork 的统一账号，在专家中心的「企业智能体」点击获授权智能体的「新建对话」，进入 mosswork 标准聊天页。也可以从聊天侧栏选择企业专家，打开已有会话继续提问。桌面应用使用随客户端打包的页面，需要包含该入口的客户端版本。也可以直接打开 moss-server 的网页专家中心。

## 一键部署后接通 Enterprise

单机安装器会同时启动 moss-server 和 Enterprise，自动生成登录密钥。下面使用默认安装目录 `/opt/moss-server`，指定过 `--install-dir` 就替换成实际目录。离线安装和系统要求见[一键部署指南](../../docker/enterprise/INSTALL.md)。

### 内网 HTTP

首次安装时，在 **Linux 部署主机**上把 `--bind` 传给安装脚本。将 `10.0.1.180` 换成访问者浏览器可达的本机私网 IPv4 地址。

```sh
curl -fsSL https://github.com/sudoprivacy/mosswork/releases/latest/download/install-moss-server.sh |
  sudo bash -s -- --bind 10.0.1.180
```

安装器会用这个地址生成两个入口。对已用默认参数安装、监听 `0.0.0.0` 的实例，用 `sudoedit /opt/moss-server/.env` 补上内网地址，再运行 `sudo bash /opt/moss-server/start.sh`。旧版安装后如果内网地址为空，也补这一项。

```dotenv
MOSSWORK_ENTERPRISE_LAN_HOST=10.0.1.180
```

默认打开 `http://10.0.1.180:8088` 登录 moss-server，打开 `http://10.0.1.180:8780` 进入 Enterprise。若原来填写过 `MOSSWORK_COMPANY_URL`、`MOSSWORK_ENTERPRISE_ORIGIN` 或 `MOSSWORK_ENTERPRISE_CALLBACK`，清除旧地址或更新到当前入口。

### HTTPS

下面以同机 Caddy 和两个域名为例。先把两个域名指向代理主机，再用 `sudoedit /opt/moss-server/.env` 更新这三项。

```dotenv
MOSSWORK_BIND_ADDRESS=127.0.0.1
MOSSWORK_COMPANY_URL=https://ai.example.com
MOSSWORK_ENTERPRISE_ORIGIN=https://enterprise.example.com
```

在 Caddyfile 中加入两个站点。使用 Caddy 自动签发公网证书时，确保 DNS 已生效，公网可访问代理的 80 和 443 端口。

```caddyfile
ai.example.com {
    reverse_proxy 127.0.0.1:8088
}

enterprise.example.com {
    reverse_proxy 127.0.0.1:8780
}
```

如果两个入口共用域名，把 `MOSSWORK_ENTERPRISE_ORIGIN` 改为 `https://ai.example.com:8780`，增加 `MOSSWORK_ENTERPRISE_PORT=18780`，并把 Caddy 的 Enterprise 站点替换为下面这段。浏览器需要能访问代理的 `8780` 端口。

```caddyfile
https://ai.example.com:8780 {
    reverse_proxy 127.0.0.1:18780
}
```

清除旧的 `MOSSWORK_ENTERPRISE_LAN_HOST` 和 `MOSSWORK_ENTERPRISE_CALLBACK`，运行 `sudo bash /opt/moss-server/start.sh` 并重新加载代理。

### 验收登录

1. 用 `sudo cat /opt/moss-server/initial-admin.json` 查看初始账号。首次登录 moss-server 后修改初始密码。
2. 打开 Enterprise，点击「企业统一登录」。浏览器应跳到配置的 moss-server 地址，使用同一账号登录后返回 Enterprise 控制台。系统自动在 Enterprise 入口后加 `/auth/callback` 作为回调地址。
3. 按下节配置模型、发布智能体并授权。用获授权的员工账号在 moss-server 专家中心打开该智能体，发送一条消息验证运行。

## 发布第一个智能体

1. 在 moss-server 的「管理 → 模型」配置供应商、API Key 和模型，并在员工权限中分配模型。
2. 打开 Enterprise「资源库」，可以查看内置技能、专家和已有技能包，也可以从资源市场将技能安装到技能包。在「连接器凭证」创建企业连接器、填写 Key 或 Token。创建或编辑智能体时按名称选择技能、专家和连接器。发布时会保存技能、专家指令和所选连接器的工具名称与参数。聊天直接读取该版本的工具定义，执行工具时核对相应实例与授权。获运行授权的员工可使用这些工具，企业凭证由服务端调用，管理员可在原实例上轮换密钥。关联员工个人连接器时，执行权限取决于员工自己的授权。
3. 创建企业专家，在配置页选择模型、填写提示词并保存。可以录入专用模型 Key，发布后的员工会话通过 Enterprise 使用该凭证。在「技能」中查看已安装技能、启用内置技能、浏览资源市场或从技能包添加到草稿。试跑后可以在会话页继续提问，每轮的「运行详情」保留执行轨迹。验证完成后在「版本管理」发布草稿。
4. 在「员工授权」选择部门或员工，授予运行权限。新会话使用当前生产版本，已有会话沿用启动时的版本。停用、撤销授权和资源禁用均会在运行时检查。
5. 在「运行监控」打开会话查看结果与工具调用记录。已授权的连接器工具直接执行，员工授权可以限定可用工具。

## 数据与升级

Enterprise 与 moss-server 连接同一 PostgreSQL 数据库。容器启动时执行 Django 的增量迁移，创建或更新控制台的表。专家专用模型 Key 由 Enterprise 加密保存，解密依赖部署环境中的 Enterprise 会话密钥。共享模型凭证由 moss-server 管理。Enterprise 的工作区位于持久卷 enterprise_workspaces，按专家、试跑或生产环境、员工及会话隔离。Enterprise 容器加载同一仓库的 moss-harness，持久化版本、会话和执行记录，从共享数据库读取已发布的模型配置和员工额度，直接调用模型供应商。连接器通过 moss-server 的连接器代理执行。

从仅保存工具名称的版本升级后，在部署目录执行一次 `docker compose exec -T enterprise python manage.py backfill_tool_definitions`，为已有版本和试跑会话补齐参数定义。暂时离线的连接器恢复后可以重跑。

备份和升级时保留安装目录的 `.env`（含 Enterprise 密钥）、共享 PostgreSQL 数据和 `enterprise_workspaces` 卷。源码部署和运维步骤见[企业部署与恢复](../../docker/enterprise/README.md)。
