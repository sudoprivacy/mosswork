# 钱包在线充值

用户在「钱包 → 在线充值」选择微信支付或支付宝，输入人民币金额后下单。用所选支付应用扫描富友返回的二维码。到账结果和订单记录可在钱包中查看。

## 商户配置

微信支付和支付宝共用一套富友聚合支付商户配置。在服务端 `MOSSWORK_HOME` 目录下的 `config.json` 中填写 `fuiou` 和 `recharge`，默认文件为 `~/.mosswork/config.json`。将下方示例中的商户代码、回调域名、商户私钥和富友公钥换成当前环境的值，重启 moss-server 后生效。

```json
{
  "fuiou": {
    "environment": "sandbox",
    "merchant_code": "<商户代码>",
    "public_base": "https://wallet.example.com",
    "private_key": "<商户私钥的单行 Base64 文本>",
    "fuiou_public_key": "<富友公钥的单行 Base64 文本>",
    "timeout_ms": 10000
  },
  "recharge": {
    "min_amount_cny": "10.00",
    "order_expire_minutes": 30
  }
}
```

从旧配置切换时，删除 `private_key_file` 和 `fuiou_public_key_file` 两项，直接填写密钥文本。包含配置的备份也会包含商户私钥，请限制配置文件和备份的访问权限。

| 字段 | 填写内容 |
|---|---|
| `merchant_code` | 富友分配的商户代码，使用字符串保留前导零 |
| `private_key` | 商户 RSA 私钥文本 |
| `fuiou_public_key` | 富友 RSA 公钥文本 |
| `public_base` | 接收支付通知的公网地址。服务端允许 HTTP 或 HTTPS，生产环境建议使用 HTTPS。HTTP 回调需要在商户环境确认可达。 |
| `environment` | 富友测试环境使用 `sandbox`（默认），正式环境使用 `production` |
| `timeout_ms` | 支付、查单和退款接口的超时时间，默认 10000 毫秒 |
| `test_api_url`、`prod_api_url` | 可选。分别覆盖测试、正式环境的支付和查单网关，默认使用富友对应环境的 HTTPS 地址 |
| `test_refund_url`、`prod_refund_url` | 可选。分别覆盖测试、正式环境的退款网关 |

密钥支持 PEM、Base64 编码的 DER 或 PEM。内联 PEM 在 JSON 字符串里用 `\n` 表示换行。具有 `billing.finance` 权限的管理员可通过 `GET /api/admin/payments/channels` 查看配置状态。该状态仅反映本机配置是否可加载，真实收款需完成商户联调。

服务启动后在后台校验支付配置。支付、查单和退款网关必须使用 HTTPS。回调地址和网关地址均不可包含登录凭据、查询参数或片段。配置加载中或校验失败时，在线支付暂不可用，其他功能可继续使用。管理员可在服务端日志查看出错字段，修正后重启服务。

文件中的商户配置优先。仅在省略 `fuiou` 或将商户、密钥和回调地址全部留空时，沿用系统密钥库中的配置。已有商户配置接口 `PUT /api/admin/payments/channels/fuiou` 在文件管理商户时返回 HTTP 409。在切换商户或环境前，请先完成在途订单和退款处理。

## 充值规则

`recharge.min_amount_cny` 为最低在线充值金额，单位为人民币元，最多两位小数。省略或填 `null` 时依次读取系统设置 `credit.online_min_micro_cny`、环境变量 `MOSSWORK_CREDIT_ONLINE_MIN_MICRO`，默认 10 元。系统设置和环境变量的单位是微元。

`recharge.order_expire_minutes` 为新建在线充值单的有效分钟数，默认 15 分钟。已创建的订单按各自记录的到期时间处理。

## 支付通知与退款

微信支付的通知路径为 `/api/payments/webhooks/fuiou_wechat`，支付宝为 `/api/payments/webhooks/fuiou_alipay`。下单时服务端会将相应的完整 URL 传给富友。公网入口需将这两个 POST 路径转发到 moss-server。

服务端解密富友的通知，按原商户订单号、下单日期向富友查单，核对金额后入账。金额以人民币分与富友交互。重复通知只入账一次。取消或到期会在钱包中关单，关单后确认收款会进入原路退款流程。

在「钱包与财务 → 充值单」申请线上退款时，选择「原路退回」。提交后请核对原充值单号、退款单号和金额。将鼠标悬停在退款状态上或点按状态，可以查看退款方式。

「退款待审批」表示申请仍在系统内，尚未提交富友。申请人不能批准自己的申请，需由另一位拥有财务确认权限的人员审核。批准后，系统定期向原商户的富友退款接口提交原路退款。线下打款需由财务另行办理。

「支付渠道退款中」表示系统正在用同一退款单号查询结果，确认成功后才登记打款。核对部分退款或多次申请时，以对应退款单的状态为准。已有充值订单按下单时保存的渠道查账和退款。
