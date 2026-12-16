# 外部活动注册与 Token 额度：相对 v0.0.18 的差距评估

基线是 `sudoprivacy/mosswork` tag `v0.0.18`（`1300f1aba0af09dc45ad7ea08ab586187ac5ff1f`）。PRD 按 v0.0.7 / schema 039→040 编写。本文件记录真实代码与 PRD 的差异，以及已落地的适配。部署选型已确认：生产数据库为 PostgreSQL，整套服务用 Docker Compose，人机校验为 Cloudflare Turnstile。

## 契合度

后端仍是 FastAPI + `src/octop/infra` 领域层 + `api/routers` 薄适配。SQLite 与 PostgreSQL 共用编号迁移，`DatabasePool.transaction()` 在 SQLite 上是 `BEGIN IMMEDIATE`，在 PostgreSQL 上是 psycopg 事务。`users.id` 是整数主键，和 PRD 里 `REFERENCES users(id)` 的方向一致。`usage_log.id`、`user_policies`、`secrets`、`audit_log`、JWT、`require_admin`、`ModelAccess`、`try_bootstrap_default_agent`、验证码注册表里的 Turnstile provider，都可以直接扩展。

`company_runtime` 已经存在。PRD 点名的 `service.py` 第 393/552/687 行对不上 v0.0.18：余额预检在 `start` 与 `model`，用量写入在 `model` 的收尾。工具循环的每一轮都会再次进入 `model`，因此预检挂在这里，而不是按旧行号打补丁。

## 关键差异与适配

| PRD 假设 | v0.0.18 实际 | 适配 |
| --- | --- | --- |
| Migration 040，从 039 升级 | 040 引入活动与钱包，041 增加短信投递状态，042 增加计费快照、补扣、并发租约与短信活动归属 | SQLite 和 PostgreSQL 均使用对应的编号迁移，升级后的 `_schema_version` 为 42 |
| PostgreSQL 上 `users.id` 为 BIGINT | `users.id` 与 `usage_log.id` 都是 INTEGER | 用户外键和 `usage_log_id` 沿用 INTEGER，金额用 BIGINT 存储微元 |
| `infra/identity/phone_auth.py` 可复用存码表 | 该模块只读写独立规范库里的 `phone_login_codes`，产品迁移里没有这些表 | 产品库新增 `phone_sms_codes` / `phone_sms_sends`。只复用 `normalize_phone` 与 HMAC 思路。时间戳用秒，与本仓库 `now_ts()` 一致 |
| 登录验证码总是图形/Turnstile 插件配置 | 默认 captcha 是本地 slider，不校验远端 token | 活动发码单独走 `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY`。`TURNSTILE_MOCK=1` 时接受 `TURNSTILE_MOCK_TOKEN`（默认 `mock-ok`），不访问 Cloudflare |
| 内置 H5 路由在 `App.tsx` | 仪表盘路由在 `dashboard/src/App.tsx` 与 `dashboard/src/routes/index.tsx` | 公开路由 `/e/:qrToken` 放在登录同等位置，不经过 `AuthGuard` |
| 领券响应示例里 `status: claimed` 且 `auto_redeemed: true` | 状态机要求自动激活后凭证为 `redeemed` | 响应 `status` 是落库后的状态。自动激活时为 `redeemed`，`auto_redeemed` 为 true |
| 老用户领券后改成活动角色 | `users.role` 同时承担权限 | 只给新开户套用 `grant_role_id`（缺省 `external_event_user`）。已有账号保留原角色，避免把管理员降级。模型白名单和 `credit_billing=1` 仍会合并 |
| handoff 只出现在接口说明 | 没有对应表 | 增加 `promo_handoff_tokens`，保存哈希，5 分钟、单次消费。响应带 `Referrer-Policy: no-referrer` |
| 非 Token 插件按次计价 | `model_pricing` 只有每百万 token 单价 | `plugin:` 前缀的 `input_micro_cny_per_1m` 表示每调用一次的微元，不再除以 1_000_000 |
| 并发槽跨进程 | 服务可以多 worker | 2–3 路限制使用数据库租约，Web、桌面和各 worker 共享 |

`auto_redeem_on_claim` 的列默认值是 `1`。活动用户物理删除会被 `credit_grants` / `credit_ledger` 的 `ON DELETE RESTRICT` 以及 `assert_user_deletable` 拦住，只能禁用账号。

PostgreSQL 领券、兑换在事务内 `SELECT … FOR UPDATE`。SQLite 单连接写锁加上 `UPDATE … WHERE status = 'unclaimed'`，同一 `qr_token` 只有一个成功。

## 已接入的运行时护栏

- 开启 `credit_billing` 后，可用余额低于 ¥0.05（50,000 微元）返回 `CREDIT_EXHAUSTED`。
- 未定价模型返回 `MODEL_PRICING_MISSING`。
- 单账号同时流式请求默认最多 3 路，超出返回 `CREDIT_STREAM_LIMIT`（HTTP 429）。`company_runtime` 的每一轮 `model` 以及 Web 工具循环的 `awrap_model_call` 都会重新预检。
- 新建数据库时，「活动用户」和「用户」使用相同的默认模块权限。管理员在「用户 → 角色管理」可独立编辑两个模板，已有活动角色保留已保存的授权。活动成员在下一次请求时使用当前角色的模块权限，个人工具和子智能体页面校验专家归属。公开券注册时按当前模板复核可授予范围，含后台或监控权限的模板不能通过公开券新授予。联网搜索、生图、语音在没有 `plugin:` 单价时 403；配置单价后按次扣微元。
- 扣费按 `expires_at, id` FEFO。超出余额扣到 0，并在 `meta_json.overflow_micro_cny` 记录差额。同一 `usage_log_id` 重复结算被唯一索引挡住。负向调账默认余额不足即拒绝。

## 对照 PRD 复验

| 场景 | 通过条件 | 专项测试 |
| --- | --- | --- |
| 扫码领券与激活 | 同码并发只有一个领取人。本人验证后可找回。默认自动到账，手动活动在用户确认后到账。二维码 ZIP 只包含每份凭证的 PNG | `tests/unit/promos/`、`dashboard/src/pages/EventClaim/index.test.tsx`、`dashboard/src/pages/Login/PhoneLoginTab.test.tsx` |
| Web 与桌面消费 | 同一用户共享余额。每次模型调用有独立用量和扣款，重放调用只扣一次。低余额、未定价及超并发在调用前阻断 | `tests/unit/company_runtime/test_event_runtime.py`、`tests/unit/gateway/test_usage_record.py` |
| 工具和插件 | 未启用独立工作区时，活动账号的服务端执行工具调用被拒绝。启用后，同角色同资源授权的账号可在各自工作区执行，主机工具仍不可用。已定价的按次插件先预留额度，成功后扣款，供应商拒绝时释放预留 | `tests/unit/credits/test_event_http_policy.py`、`tests/unit/credits/test_runtime_payments.py` |
| 钱包与财务对账 | 四类用量按供应商、模型与调用时单价结算。按活动及时间窗核对四张表，资金守恒差额为 0 微元 | `tests/unit/credits/test_event_wallet_completion.py` |
| 数据库升级 | SQLite 和 PostgreSQL 均能从空库初始化，也能从 039 保留原有用户升级到 042 | `tests/unit/credits/test_event_wallet_completion.py`、`tests/unit/db/test_sms_status_migration.py` |

钱包测试默认运行 SQLite。将 `MOSSWORK_TEST_DATABASE_URL` 指向专用 PostgreSQL 测试库，可对两个数据库运行同一组用例。

## 部署与外部依赖

生产组合见 `docker/docker-compose.event.yml` 与 `docs/event-token-deploy.md`。

上线前需要人工确认：

1. PostgreSQL 口令、`MOSSWORK_DATABASE_URL` 指向 Compose 内的 `postgres` 服务。
2. Cloudflare Turnstile 的站点密钥与私钥；生产环境 `TURNSTILE_MOCK=0`。
3. 腾讯云短信 SdkAppId、签名、模板、地域、SecretId、SecretKey。签名和模板审核要提前完成。
4. `MOSSWORK_COMPANY_URL` 为正式 HTTPS 域名。独立静态站才需要 `MOSSWORK_CORS_ORIGINS` 或 Nginx 反代。
5. 可选：`CLOUDFLARE_TUNNEL_TOKEN`，以及 edge profile 的 Nginx。
6. 活动模型的人民币单价、角色模板 `external_event_user`、桌面安装包是否已放到 `GET /api/auth/client-downloads` 能返回的位置。
7. 向客户交付独立二维码 PNG，客户自行制卡。抽检后作废测试券。负向调账是否允许实扣（`MOSSWORK_CREDIT_ADJUST_ALLOW_PARTIAL`）。

独立桌面登录窗与 Web 共用手机号认证和交接接口。桌面登录通过公司域名承载的人机验证页取得验证码令牌。
