# 企业智能体控制台

企业管理员在独立的 Enterprise 页面创建、试跑和发布智能体。员工使用 mosswork 的统一账号，在专家中心的「企业智能体」点击获授权智能体的「新建对话」，进入 mosswork 标准聊天页。也可以从聊天侧栏选择企业专家，打开已有会话继续提问。桌面应用使用随客户端打包的页面，需要包含该入口的客户端版本。也可以直接打开 moss-server 的网页专家中心。

## 发布第一个智能体

1. 在 moss-server 的「管理 → 模型」配置供应商、API Key 和模型，并在员工权限中分配模型。
2. 打开 Enterprise「资源库」，可以查看内置技能、专家和已有技能包，也可以从资源市场将技能安装到技能包。在「连接器凭证」创建企业连接器、填写 Key 或 Token。创建或编辑智能体时按名称选择技能、专家和连接器。发布时会保存技能、专家指令和所选连接器的工具名称与参数。聊天直接读取该版本的工具定义，执行工具时核对相应实例与授权。获运行授权的员工可使用这些工具，企业凭证由服务端调用，管理员可在原实例上轮换密钥。关联员工个人连接器时，执行权限取决于员工自己的授权。
3. 创建企业专家，在配置页选择模型、填写提示词并保存。可以录入专用模型 Key，发布后的员工会话通过 Enterprise 使用该凭证。在「技能」中查看已安装技能、启用内置技能、浏览资源市场或从技能包添加到草稿。试跑后可以在会话页继续提问，每轮的「运行详情」保留执行轨迹。验证完成后在「版本管理」发布草稿。
4. 在「员工授权」选择部门或员工，授予运行权限。新会话使用当前生产版本，已有会话沿用启动时的版本。停用、撤销授权和资源禁用均会在运行时检查。
5. 在「运行监控」打开会话查看结果与工具调用记录。已授权的连接器工具直接执行，员工授权可以限定可用工具。

## 部署

Enterprise 与 moss-server 连接同一 PostgreSQL 数据库。容器启动时执行 Django 的增量迁移，创建或更新控制台的表。专家专用模型 Key 由 Enterprise 加密保存，解密依赖部署环境中的 Enterprise 会话密钥。共享模型凭证由 moss-server 管理。Enterprise 的工作区位于持久卷 enterprise_workspaces，按专家、试跑或生产环境、员工及会话隔离。Enterprise 容器加载同一仓库的 moss-harness，持久化版本、会话和执行记录，从共享数据库读取已发布的模型配置和员工额度，直接调用模型供应商。连接器通过 moss-server 的连接器代理执行。

从仅保存工具名称的版本升级后，在部署目录执行一次 `docker compose exec -T enterprise python manage.py backfill_tool_definitions`，为已有版本和试跑会话补齐参数定义。暂时离线的连接器恢复后可以重跑。

先准备 moss-server 的 Compose 环境，再在同一环境文件中设置以下变量。

| 变量 | 值或用途 |
| --- | --- |
| `MOSSWORK_COMPANY_URL` | 员工浏览器访问 moss-server 的地址 |
| `MOSSWORK_ENTERPRISE_ORIGIN` | 可选。独立域名填写完整控制台根地址，同主机 HTTPS 默认沿用员工登录地址的主机名 |
| `MOSSWORK_ENTERPRISE_PUBLIC_PORT` | 可选。浏览器端口不同于宿主机映射端口时填写 |
| `MOSSWORK_ENTERPRISE_CALLBACK` | 通常留空，自动使用控制台根地址加 `/auth/callback`。已有配置须与此地址一致 |
| `MOSSWORK_ENTERPRISE_URL` | `http://enterprise:8000`，供 moss-server 转发员工请求 |
| `MOSSWORK_ENTERPRISE_PORT` | Enterprise 宿主机端口，默认 `8780` |
| `MOSSWORK_ENTERPRISE_LAN_HOST` | 通过 HTTP 测试时设为明确的内网主机名或 IP。HTTPS 可留空 |
| `MOSSWORK_ENTERPRISE_SESSION_SECRET`、`MOSSWORK_ENTERPRISE_OAUTH_SECRET`、`MOSSWORK_ENTERPRISE_RUNTIME_SECRET` | 分别生成独立随机值，如各运行一次 `openssl rand -hex 48`，保存至部署环境文件 |
| `MOSSWORK_ENTERPRISE_IMAGE` | 与当前 moss-server 版本配套的 Enterprise 镜像 |

源码部署使用 `docker/enterprise/compose.yml`，先构建 mosswork 服务镜像，再构建 enterprise 服务镜像。离线部署使用 `compose.release.yml`，通过标准安装器自动载入四个配套镜像并启动控制台。默认入口为 `http://localhost:8780`，首次部署自动生成三个独立密钥，升级沿用现有密钥和工作区。检查 moss-server 的 `/api/health/ready` 和控制台的 `/health/ready`。原型的本机演示数据可留在原数据库，服务器上的员工授权始终绑定该服务器自己的用户 ID。
