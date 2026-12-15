# 编写 mosswork 技能资源包

可以直接上传这份模板试用。制作自己的技能时，修改下列文件。

1. **必填**　`market.json` 定义市场卡片。单个技能建议让 `name` 与下方的中文展示名称一致。
2. **必填**　`SKILL.md` 的 YAML 文件头填写 `name` 和 `description`，其后写非空正文。根目录布局要求 `name` 与市场 `slug` 一致。正文交代适用场景、输入、步骤、输出和异常处理。
3. **建议填写**　参照模板里的 `metadata.mosswork.label.zh` 填写对话中的中文展示名。`label.en` 和双语 `summary` 按需填写。运行时通过 `/slug` 调用。
4. **可选附件**　脚本放 `scripts/`，资料放 `references/`，还可使用 `assets/`、`examples/`、`tests/`。已有第三方技能也可整体放在 `skill/`，保留原作者的 `name` 和相对路径，入口为 `skill/SKILL.md`。两种入口只选一个，`market.json` 始终在包根目录。

## 按需接入业务凭据

**通过内置工具请求 API**　把下段加在同一个 `SKILL.md` 的 YAML 文件头中。`mosswork` 与 `metadata` 同级。将示例模板标识换成现场已有的凭据模板 ID。

```yaml
mosswork:
  credential_requirements:
    - id: equipment-read
      template_ref: equipment-api
      required: true
```

在技能正文中说明何时调用 `credential_http`，传入技能 `slug` 作为 `skill`，需求的 `id` 作为 `binding_alias`，以及业务请求的方法和相对路径。每个需求的 ID 在当前技能内唯一，使用 1 至 64 个字母、数字、下划线或连字符。

**由 Python 或 Node 脚本请求 HTTPS API**　把以下字段合并到技能的 `market.json`，并让脚本读取这里声明的服务地址变量。若 SDK 需要令牌变量，再填写同前缀的 `token_env`。地址变量使用 `*_BASE_URL`、`*_API_URL` 或 `*_ENDPOINT`。令牌变量使用同前缀的 `*_TOKEN` 或 `*_API_KEY`。可直接执行 `python3 "<已安装技能目录>/scripts/query.py"` 或对应的 Node 脚本。

```json
{
  "network": {
    "scope": "brokered_https",
    "services": [
      {"id": "EQUIPMENT_BASE_URL", "template_ref": "equipment-api", "token_env": "EQUIPMENT_API_KEY"}
    ]
  }
}
```

安装时平台会生成 `mosswork-services.json` 并登记对应需求，ZIP 中省略该文件。对同一服务选用相应的声明方式，避免重复的需求 ID。填写变量名和引用即可，真实凭据保存在凭据库。

## 安装后验证

在「技能包 → 资源市场」把已发布的技能安装到目标技能包，再到专家的「个性化 → 技能 → 技能包」挂载。若有凭据需求，由管理员配置对应凭据模板、目标 HTTPS 服务与允许的方法和路径，使用者在专家的技能详情中绑定获授权的凭据。打开对话的「＋ → 技能」，用中文展示名和英文标识分别搜索并选中，输入一份测试资料验证输出。
