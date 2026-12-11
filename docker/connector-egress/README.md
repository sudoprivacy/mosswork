# 在单节点 moss-server 上运行自定义 stdio MCP

moss-server 通过当前节点的 Docker daemon 为每次 stdio 会话启动独立容器。专家、运行器和出口代理应使用同一节点上的配置。企业单节点 Compose 已为 moss-server 挂载 Docker socket。使用本地 Python 服务时，运行服务的账户需要能够访问 Docker daemon。

## 启动连接器出口

从仓库根目录执行以下命令。ShareOne MCP 0.1.0 的默认业务地址为 `https://s.shareone.vip`。

```sh
docker pull node:24-alpine
MOSSWORK_CONNECTOR_ALLOWED_HOSTS=registry.npmjs.org,s.shareone.vip \
  docker compose -f docker/connector-egress/compose.yml up -d
```

`MOSSWORK_CONNECTOR_ALLOWED_HOSTS` 在**出口代理**上设置，所有连接器容器共享此部署级域名列表。修改后重新执行同一条 Compose 命令。出口只接受到所列精确公网域名的 HTTPS CONNECT，端口为 443。镜像内的 npm 和 Node fetch 使用注入的代理。其他客户端需要支持 HTTPS 代理。调用额外的存储域名需配置相应目标。

moss-server 默认使用 `node:24-alpine` 镜像和 `mosswork_connector_proxy` 卷。部署方可在 moss-server 进程上设置 `MOSSWORK_CONNECTOR_IMAGE` 或 `MOSSWORK_CONNECTOR_PROXY_VOLUME`。离线使用镜像中已有的程序，可将卷名显式设为空字符串。自定义镜像需要提供 Node、timeout 并允许运行身份 1000:1000 使用 /tmp。

## 添加和使用

在自定义 MCP 编辑器导入以下 JSON，保存并在专家对话的连接器列表选中 ShareOne。

```json
{
  "shareone": {
    "transport": "stdio",
    "command": "npx",
    "args": ["-y", "@online2311/shareone-mcp@0.1.0"],
    "env": {"SHAREONE_API_KEY": ""},
    "enabled": true,
    "default_open": true
  }
}
```

空字符串声明一个要补填的字段。运行时在对话中填写凭证卡，默认仅用于本次任务。也可以在连接器设置中事先填写并保存。HTTP MCP 使用 `transport: "streamable_http"`、`url` 和 `headers`，header 值同样可以留空。完整的 Authorization header 应含服务所需的认证前缀。共享后，其他用户可看到 URL、命令和参数。将私密值放在 headers 或 env，接收方首次使用时填写自己的值。

运行器支持 `npx [-y|--yes] 包名[@版本] [参数…]`。软件包按该参数安装，安装阶段关闭 npm 生命周期脚本。使用精确版本可重复选择同一直接依赖版本。直接命令须位于运行器镜像中。每次连接的容器寿命上限为 150 秒。运行器只持有该连接器的私有配置和临时目录，主服务的文件、Docker socket 和专家工作区均未挂入。

ShareOne 0.1.0 提供提交页面、提交文件、提交远程来源和更新元数据四个写工具。其工具发现可以验证 MCP 握手。上传专家工作区中的文件还需要显式传输文件内容。

## 使用 ShareOne 技能查询账号

市场中的 ShareOne 技能 1.9.3 使用模板 `shareone-api`。管理员可在凭证模板中将其设为个人 API Key，配置 `X-API-Key`、服务的 HTTPS 地址和所需的路径权限。原版技能脚本默认使用 `https://shareone.app`，账号查询使用 `GET /api/v1/me`。连接器的 npm 包和市场技能有各自的服务地址。

在专家中启用该技能后，可以在对话里让专家查询当前账号。首次执行时，用户在凭证卡选择已有凭证或输入 Key，默认仅供本次任务使用。也可以提前在「我的凭证」创建凭证，再到专家的技能详情完成绑定。自建技能可用同样的方式声明模板和需求。在 `credential_http` 调用中填写技能目录名 `skill` 和需求 ID `binding_alias`，多个技能使用相同需求名称时也可以确定授权对象。
