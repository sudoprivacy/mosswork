# 钱包在线充值

用户在「钱包 → 在线充值」选择微信支付或支付宝，输入人民币金额后下单。用所选支付应用扫描富友返回的二维码。到账结果和订单记录可在钱包中查看。

## 商户配置

微信支付和支付宝共用一套富友聚合支付商户配置。在服务端 `MOSSWORK_HOME` 目录下的 `config.json` 中填写 `fuiou` 和 `recharge`，默认文件为 `~/.mosswork/config.json`。将下方示例中的商户代码、回调域名和两个密钥路径换成当前环境的值，重启 moss-server 后生效。

```json
{
  "fuiou": {
    "environment": "sandbox",
    "merchant_code": "<商户代码>",
    "public_base": "https://wallet.example.com",
    "private_key_file": "/app/secrets/fuiou_private_key.pem",
    "fuiou_public_key_file": "/app/secrets/fuiou_public_key.pem",
    "timeout_ms": 10000
  },
  "recharge": {
    "min_amount_cny": "10.00",
    "order_expire_minutes": 30
  }
}
```

密钥文件支持绝对路径和相对于 `config.json` 所在目录的路径。容器部署时填写容器内的挂载路径。每把密钥只选一种来源。使用文件时，服务端读取文件内容，配置备份只包含路径。直接写在 `config.json` 中的密钥也会进入配置备份。

| 字段 | 填写内容 |
|---|---|
| `merchant_code` | 富友分配的商户代码，使用字符串保留前导零 |
| `private_key_file` 或 `private_key` | 商户 RSA 私钥文件路径或密钥文本 |
| `fuiou_public_key_file` 或 `fuiou_public_key` | 富友 RSA 公钥文件路径或密钥文本 |
| `public_base` | 可以接收富友通知的 mosswork 公网 HTTPS 地址 |
| `environment` | 富友测试环境使用 `sandbox`（默认），正式环境使用 `production` |
| `timeout_ms` | 支付、查单和退款接口的超时时间，默认 10000 毫秒 |
| `test_api_url`、`prod_api_url` | 可选。分别覆盖测试、正式环境的支付和查单网关，默认使用富友对应环境的 HTTPS 地址 |
| `test_refund_url`、`prod_refund_url` | 可选。分别覆盖测试、正式环境的退款网关 |

密钥支持 PEM、Base64 编码的 DER 或 PEM。内联 PEM 在 JSON 字符串里用 `\n` 表示换行。具有 `billing.finance` 权限的管理员可通过 `GET /api/admin/payments/channels` 查看配置状态。该状态仅反映本机配置是否可加载，真实收款需完成商户联调。

文件中的商户配置优先。省略 `fuiou` 或将商户、密钥和回调地址全部留空时，沿用系统密钥库中的配置。已有商户配置接口 `PUT /api/admin/payments/channels/fuiou` 在文件管理商户时返回 HTTP 409。在切换商户或环境前，请先完成在途订单和退款处理。

## 充值规则

`recharge.min_amount_cny` 为最低在线充值金额，单位为人民币元，最多两位小数。省略或填 `null` 时依次读取系统设置 `credit.online_min_micro_cny`、环境变量 `MOSSWORK_CREDIT_ONLINE_MIN_MICRO`，默认 10 元。系统设置和环境变量的单位是微元。

`recharge.order_expire_minutes` 为新建在线充值单的有效分钟数，默认 15 分钟。已创建的订单按各自记录的到期时间处理。

## 支付通知与退款

微信支付的通知路径为 `/api/payments/webhooks/fuiou_wechat`，支付宝为 `/api/payments/webhooks/fuiou_alipay`。下单时服务端会将相应的完整 URL 传给富友。公网入口需将这两个 POST 路径转发到 moss-server。

服务端解密富友的通知，按原商户订单号、下单日期向富友查单，核对金额后入账。金额以人民币分与富友交互。重复通知只入账一次。取消或到期会在钱包中关单，关单后确认收款会进入原路退款流程。

原路退款使用同一商户的富友退款接口，按原支付单号发起。处理中使用同一退款单号查询，确认成功后登记打款。已有充值订单按下单时保存的渠道查账和退款。
