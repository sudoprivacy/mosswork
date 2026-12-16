# 外部活动额度：PostgreSQL 与 Compose 部署

生产数据库使用 PostgreSQL。SQLite 仍用于本地开发，迁移脚本成对维护。PRD 中的 Migration 040 在 v0.0.18（已发布 schema 35）上落成 **040_promo_events_and_credits**，接在 main 已发布的 039 之后。

## 启动

在仓库根目录：

```bash
cp .env.example docker/event.env
```

至少填写：

- `MOSSWORK_COMPANY_URL`：印在二维码上的 HTTPS 源，不含路径。
- `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY`：Cloudflare Turnstile。本地联调可设 `TURNSTILE_MOCK=1`，此时接受 `TURNSTILE_MOCK_TOKEN`（默认 `mock-ok`），不会请求 Cloudflare。
- `MOSSWORK_SMS_SECRET_ID` / `MOSSWORK_SMS_SECRET_KEY` 以及签名、模板、SdkAppId。不要把密钥写进镜像或源码。也可在管理端「活动额度」写入 secrets 表。
- `MOSSWORK_PG_PASSWORD`：替换默认口令。

然后：

```bash
docker compose --env-file docker/event.env -f docker/docker-compose.event.yml up -d --build
```

应用通过 `MOSSWORK_DATABASE_URL=postgresql://…@postgres:5432/mosswork` 连接同一 Compose 网络中的 PostgreSQL。连接池是 `psycopg_pool`，写事务使用 `BEGIN`，领券与兑换在 PostgreSQL 上对凭证行执行 `SELECT … FOR UPDATE`。

`MOSSWORK_PG_USER`、`MOSSWORK_PG_PASSWORD`、`MOSSWORK_PG_DB` 必须显式填写，Compose 不再内置默认口令。应用端口只绑定 `127.0.0.1`。公网流量走 edge（Nginx）或 tunnel（`cloudflared:2026.12.0`）。容器内的 Nginx / cloudflared 属于受信代理：设置 `TRUSTED_PROXY_CIDRS`（事件 Compose 默认包含 Docker 私网网段）后，限流读取 `CF-Connecting-IP`，否则读取最右侧的 `X-Forwarded-For`。

## 为活动账号启用隔离工作区

需要在 Web 使用工作区文件和命令工具时，在测试环境为活动 Compose 叠加 `docker/docker-compose.event.sandbox.yml`。设置 `MOSSWORK_EVENT_DATA_DIR` 为 Docker 主机上的活动数据绝对路径。执行主机需要支持 Docker 内存和 swap 限额，应用容器需要能访问 Docker socket。工作区容器使用独立卷，只挂载该工作区和已配置的只读技能包。

```bash
docker compose --env-file docker/event.env -f docker/docker-compose.event.yml -f docker/docker-compose.event.sandbox.yml up -d --build
```

从 named volume 切换前，先备份数据并核对绑定目录里的配置和数据库连接。旧工作区文件不会自动迁移到独立工作区卷。请在测试环境先导出、导入并核对已有工作区文件，再切换正式环境。

启用隔离后，使用同角色、同资源授权的扫码账号和内部账号分别验证 Web 和桌面工具。确认两者都能访问自己的工作区，且普通账号无法访问其他工作区、服务进程凭据或主机终端。缺少沙箱镜像或无法启动沙箱时，服务端工作区工具应失败。未启用隔离时，活动账号继续使用原有的受限工具集。活动额度及按次计费服务继续按原有规则结算。

## Nginx 与 Cloudflare Tunnel

同一域名承载内置 H5 `/e/:qrToken` 时启用 edge profile。Nginx 把 `/` 反代到 mosswork，并加上 `Referrer-Policy: no-referrer`。

```bash
docker compose --env-file docker/event.env -f docker/docker-compose.event.yml --profile edge up -d
```

独立静态站调用公网 API 时，把该源站列入 `MOSSWORK_CORS_ORIGINS`（逗号分隔）。不要为此增加 S2S 接口。

Tunnel 使用官方 `cloudflared` 镜像，只在设置 `CLOUDFLARE_TUNNEL_TOKEN` 后启用：

```bash
docker compose --env-file docker/event.env -f docker/docker-compose.event.yml --profile tunnel up -d
```

在 Cloudflare Zero Trust 里把主机名指到 `http://mosswork:8088`，或在同时启用 edge 时指到 `http://nginx:80`。公网入口必须是 HTTPS，以便微信内打开落地页。

## 活动短信配置

管理员在「活动额度 → 短信配置」填写腾讯云短信的 SDK AppID、签名名称、模板 ID 和地域。按腾讯云审核通过的模板选择参数：只有 `{1}` 时选「仅验证码」，`{1}` 是验证码、`{2}` 是有效分钟数时选「验证码（{1}）和有效分钟数（{2}）」。升级后，已有配置默认使用单参数。双参数模式会把验证码实际有效期以分钟填入 `{2}`。

活动领券与独立手机号登录共用发码限制。默认同一手机号间隔 60 秒可重发，每个手机号每小时最多 5 条，每个 IP 每小时最多 30 条。验证码默认 5 分钟有效，单条输错 5 次即失效。管理员可在同一页面修改并保存，后续请求即使用新配置，已发验证码保留发送时的到期时间。

使用企业发行包时，这些表单设置保存在数据库中，无需修改 `compose.release.yml`。服务进程中已有的 `MOSSWORK_SMS_COOLDOWN_SECONDS` 和 `MOSSWORK_SMS_HOURLY_LIMIT` 为尚未在后台保存的对应项提供默认值。

## 计费参数

- 并发流式上限 `MOSSWORK_CREDIT_MAX_CONCURRENT_STREAMS` 会被限制在 2–3，默认 3。同一账号的 Web 和桌面请求在数据库中共用并发名额。流关闭时释放，断线的 worker 停止续租后名额自动回收。
- 最低可用余额 `MOSSWORK_CREDIT_MIN_BALANCE_MICRO` 默认 50000（¥0.05）。
- 负向调账余额不足时默认拒绝。`MOSSWORK_CREDIT_ADJUST_ALLOW_PARTIAL=1` 时按实扣记账。
- 手输明文 `voucher_code` 直接核销尚未领取的券，默认允许（`MOSSWORK_PROMO_ALLOW_DIRECT_CODE_REDEEM=true`），与当前兑换接口行为一致。设为 `0` / `false` 后，`POST /api/credits/redeem` 对 `unclaimed` 券返回 `DIRECT_CODE_REDEEM_DISABLED`，必须先在活动页领取。已经领取、属于当前账号的券仍可兑换。

短信发送会写入 `phone_sms_sends.status`（`ok` / `failed` / `pending`）。发送失败保留失败记录并删掉未使用的验证码，失败次数不计入每小时成功发送上限。对账看板的短信发送成功率是 `ok / (ok + failed)`；选择活动时按发码所属活动统计。旧版没有记录活动归属的短信只计入全局。

对账 Excel 文件名为 `reconciliation_{slug}_{YYYYMMDD}.xlsx`，日期按服务器时区。不指定活动时为 `reconciliation_all_{YYYYMMDD}.xlsx`。

Schema 041 增加短信投递状态。042 记录原始计费快照、扣费状态、插件预留、并发租约和短信活动归属。模型调用有独立用量编号，补扣沿用快照价格。对账页会列出待结算及需人工核对的记录。

## 上线前确认

1. 腾讯云短信签名和模板已审核通过。
2. Turnstile 站点密钥与服务端密钥属于同一站点，且 `TURNSTILE_MOCK` 在生产为 `0`。
3. 将 `MOSSWORK_COMPANY_URL` 设为正式域名。面向客户导出二维码 ZIP，每份凭证对应一张独立 PNG，客户自行设计制作卡片。运营 CSV 含明文兑换码，留在运营侧。发放前抽检 3 张测试码并作废。
4. 已为活动模型写入人民币单价；未定价模型对活动用户返回 `MODEL_PRICING_MISSING`。
5. 在空库及升级前数据库副本上运行迁移至 042，抽查领券、消费流水和对账差额。
