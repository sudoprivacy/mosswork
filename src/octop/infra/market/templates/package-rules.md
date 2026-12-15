## 打包和发布

| 项目 | 填写规则 |
| --- | --- |
| 市场标识 | 保留 `format` 和本模板的 `kind`。将 `slug` 改为自己的唯一英文标识，以小写字母开头，用小写字母、数字和单个连字符分段，最多 80 字符。 |
| 市场卡片 | 必填 `name`、`description`、`version`、`changelog` 和实际适用的 `license`。版本采用三段数字，如 `1.0.0`。可选 `author`，可选图标通过 `icon_path` 指向包里已有的 `assets/` 文件。 |
| 运行环境 | 必填 `runtime`。示例中的执行目标包含 `server`，平台包含 `any`，可走当前通用安装流程。专用 Python 版本、`runtime_profile`、非空 `required_capabilities` 或必填 `configuration` 会影响安装，当前通用安装器会拒绝这些配置。脚本依赖需在执行环境预先准备。 |
| ZIP | 将本目录里的文件压成一个 ZIP，支持外面再包一层目录。Markdown 和 JSON 使用 UTF-8，使用包内相对路径。压缩和展开后分别最多 64 MiB，有效 ZIP 条目最多 2,000。排除个人数据、密钥、`.env`、`credentials.json`、缓存、符号链接及其他隐藏文件。 |

首次在「资源市场 → 导入资源」选择 ZIP，导入为草稿，核对文件后提交审核。更新已发布资源时，在原资源上选择「导入新版本」，保持 `kind`、`slug`，更新版本号和变更说明。
