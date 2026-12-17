# mosswork 与数豹双品牌构建、发行和验收方案

实现基线为 `main` 的 `18a4356`。本地构建、手动验收和正式发布共用同一品牌选择。现有发行流程已停止上传 COS，使用 GitHub Release 分发正式产物，使用 GitHub Actions 的 Artifacts 交付分支验收包。[现有工作流](../../.github/workflows/mosswork-release.yml) · [更新来源](../updates.md)

## 目标与素材

从同一个提交构建 `mosswork` 和 `shubao`。品牌决定 Web、企业后台、桌面登录页、安装器、应用和托盘的视觉资源。沿用现有产品名、应用标识、数据目录和登录协议，使现有账号和本机项目可以随客户端覆盖升级。两套包都使用主线的扫码、角色和计费逻辑，领取按钮按活动实际金额显示“立即领取1000元Token”等文案。

数豹素材可直接取自 `feature/event-prd-complete`。已从 Git 对象核对下列文件。素材从固定提交 `0b4529a658dd9168f95325dea1ecc58d538d7e73` 一次性引入，后续 CI 从当前提交读取素材。[已确认的品牌改版](https://github.com/sudoprivacy/mosswork/commit/023f97ed70e84d9c234fc4f048c9dd66f7dac36f)

| 用途 | 活动分支现有素材 |
|---|---|
| 登录与扫码页完整 Logo | `dashboard/public/shubao-logo.jpg`，336 × 224 |
| 紧凑图形与深浅色横标 | `dashboard/src/assets/shubao-mark.png`，295 × 98；`dashboard/public/logo_horizontal_dark.png`、`logo_horizontal_white.png` |
| 浏览器与 PWA | `dashboard/public/shubao-favicon.ico`、`apple-touch-icon.png`、`pwa-192.png`、`pwa-512.png` |
| Windows 与 macOS 应用图标 | `desktop/src/build/appicon.png`，512 × 512；`desktop/src/build/appicon-macos.png`，1024 × 1024 |
| 桌面托盘 | `desktop/src/assets/tray-icon.png`，96 × 96；macOS 单色模板 `desktop/src/assets/tray-icon-template.png`，88 × 88 |
| 企业后台、登录插图与空状态 | `services/enterprise/enterprise/static/shubao-icon.png` 及同目录的 Logo 和 favicon；`dashboard/public/mosswork-mascot-*` |

## 实现范围

1. 默认素材沿用 `dashboard/public/` 和 `desktop/src/`，数豹覆盖资源集中在 `brands/shubao/`。将完整 Logo、紧凑图形、深浅色横标、应用图标、托盘模板和插图按用途映射。默认版取自主线。复用已确认的成品，按目标平台生成 ICO、ICNS 和其他尺寸。分页头、HTML、PWA 清单及离线缓存都引用同一个品牌选择，扫码页使用适合页面背景的完整 Logo。[现有资源生成器](../../tools/generate_brand_assets.py)
2. 给本地 Web 构建增加 `make build-frontend BRAND=shubao`，桌面现有打包命令增加 `--brand shubao`，省略时使用 `mosswork`。导出的源码包含两套构建所需素材。Web 构建用临时目录叠加数豹资源，原生打包在各自输出目录的同级暂存目录生成图标。Docker 的 Dashboard 构建、企业后台静态资源、桌面原生登录页、内嵌 Dashboard、Go 嵌入资源及安装器都消费这个值。原生图标在编译、签名和公证前准备就绪。[桌面打包入口](../../desktop/package-company.py) · [企业后台镜像](../../services/enterprise/Dockerfile)
3. 在已有构建记录及更新清单中加入 `brand`，记录版本、源码提交和平台。带品牌的镜像使用独立标签。对外下载时，默认版沿用既有文件名，数豹版附件名包含 `shubao`。部署时把选中的安装器按服务端预期的名称放入该品牌的发行目录，保留现有企业地址编码下载名和旧客户端识别的更新文件名。[安装器与更新清单](../../src/octop/infra/setup/desktop_release.py) · [客户端文件名校验](../../desktop/src/internal/desktopupdate/source.go)
4. 企业登录页和更新接口共用当前部署的发行目录。组包时校验安装器的实际摘要与同品牌构建记录相符，服务端据此出具更新清单；新客户端核对品牌、版本、平台和摘要。新默认客户端兼容既有无品牌的默认版清单。旧数豹客户端首次升级由其连接的数豹服务提供兼容包。使用企业 Compose 默认的本地更新源；历史 COS 源继续供已有部署读取旧版本。[企业部署](../../docker/enterprise/INSTALL.md) · [客户端更新](../updates.md)

## 开发完成后的 CI 工作流

| 触发方式 | 品牌从哪里来 | 会得到什么 |
|---|---|---|
| 开发 PR | 品牌相关改动自动检查两套配置 | 校验素材可读、必需尺寸、网页引用和品牌清单；按“数豹 → 默认”连续生成一次，检查资源残留。完整安装和签名走手动验收。 |
| 手动完整验收 | 在 `mosswork release` 选择开发分支和 `brand`，两个 only 开关均关闭 | 构建选中品牌的服务、桌面安装器和可部署离线包，交付到本次运行的 Artifacts。 |
| 只验客户端 | 选择 `brand` 并启用 `qualify_clients_only` | 构建该品牌的 macOS ARM64 和 Windows x64 安装器，供检查原生图标、安装和签名。 |
| 只组离线包 | 选择 `brand` 并启用 `offline_bundle_only` | 按版本、品牌、平台从已有 GitHub Release 取对应 DMG 和 EXE，验证摘要后组包。首次验收新品牌请用完整模式，以便从本次提交生成安装器。 |
| 正式 tag | 从该 tag 内提交的发行品牌列表读取，默认仅含 `mosswork`；需交付双品牌时提交两项 | 一次生成所选品牌，在同一个 GitHub Release 草稿中核对附件、分卷和摘要，齐全后发布。 |

**一次完整构建的执行顺序**

1. **导出源码。** 解析版本和品牌列表，记录提交 SHA，沿用仓库公开源码导出范围；每次运行只导出一次。手动验收的 Summary 展示分支、SHA、品牌、构建模式，便于与下载包核对。
2. **并行构建。** 对每个品牌并行运行 Linux amd64 服务镜像、macOS ARM64 客户端、Windows x64 客户端。沿用 macOS Developer ID 签名、公证和 Gatekeeper 校验。纯 PostgreSQL 等公共输入可共享，包含品牌资源的输出按品牌分开。
3. **按品牌组包。** 同品牌服务镜像与安装器齐备后生成离线包。分支完整验收沿用 scripts、deploy、images、postgres、clients 五类下载项；Summary 列出该品牌的五个下载链接及部署命令。首次完整安装需要全部五类。复用已发布安装器时，缺包或摘要不匹配即在对应品牌的组包任务报错。
4. **验证交付。** CI 以本地发行目录启动验收服务，检查 macOS 和 Windows 下载入口、更新清单的品牌与版本，以及所选安装器的摘要。品牌 PR 回归另用同版本的混装样本，验证组包和更新清单会拒绝跨品牌安装器。分支验收到 Artifacts 结束。正式 tag 再由一个汇总任务上传所有品牌附件，共用一份覆盖全部附件的 SHA-256 清单并发布 GitHub Release。

## 维护者如何验证

### 1. 生成两套可对照的包

打开 **GitHub → Actions → mosswork release → Run workflow**，选择含此功能的开发分支，`brand` 选 `shubao`，保持 `qualify_clients_only` 和 `offline_bundle_only` 关闭。待运行成功，在 Summary 核对提交 SHA，下载同一运行的五类产物。用同一提交再跑一次 `mosswork`。两个品牌分别放入独立目录，解压各自的五个 Artifacts ZIP。[现有分支产物说明](branch-installer-artifacts.md)

### 2. 首装并检查实际界面

分别在两个独立的 Linux amd64 验收环境部署。进入各自的解压目录后，用包中的安装器安装。下面以数豹实例为例。

```sh
sudo bash install-moss-server.sh --offline --install-dir /srv/mosswork-shubao-test --port 18088
```

从浏览器打开验收服务，按下表逐项检查。桌面两套包沿用同一应用标识，比较首装效果可使用独立测试机或虚拟机快照。登录页下载的文件名携带企业地址，安装时保留该文件名。

| 操作 | 通过条件 |
|---|---|
| 浏览 Web 登录、工作台、企业后台和扫码领取页，切换深浅色 | 数豹版显示对应完整或紧凑标志，扫码页背景协调，默认版显示原有标志；favicon、PWA 和离线页也与所访问的服务一致。 |
| 从两个服务的企业登录页分别下载 DMG 和 EXE 并实际安装 | 安装器图标、macOS Dock 和托盘、Windows EXE 和托盘、桌面登录页及内嵌工作台均与下载来源一致。 |
| 在测试活动发券、扫码注册、对话消费 | 空提交提示手机号和验证码；旧券绑定预期角色；核对原券面额、到期时间、测试模型用量及对应账单。用同一组活动和价格配置对照两个品牌。 |

### 3. 验证升级和旧数豹迁移

普通候选包可用于首装验收。当前桌面更新器要求稳定版本号，升级验收需要两套递增的稳定格式测试版本（A、B），在独立验收服务使用本地更新源。可以在隔离环境构建并部署这些包，无需发布公开 tag。[版本检查](../../desktop/src/internal/desktopupdate/source.go) · [清单生成](../../tools/desktop_update_manifest.py)

1. 安装 A 版数豹客户端，登录数豹验收服务，记录一个已有账号和工作区文件。将该服务升级到 B 并放入 B 的数豹安装器。访问 `/api/update/desktop/latest/desktop-update.json`，核对 `metadata.brand`、版本、平台和摘要。在客户端点“检查更新”并完成安装，确认版本变为 B、图标仍是数豹、账号和原文件可用。默认版重复一次。
2. 用现有活动分支发出的真实旧数豹安装器重复首次升级，验证旧程序接受服务端提供的文件名和下载路径。若旧包为预发行版本，按现有机制先从数豹服务登录页覆盖安装稳定版，再验证后续自动升级。
3. 在测试副本中将数豹安装器与默认版构建记录混放，组包应提示品牌或摘要不匹配。用默认版清单对数豹新客户端做校验，应在替换应用文件前终止。保存两次工作流运行链接、构建 SHA、品牌、首装截图和升级前后版本，作为验收记录。

## 本地构建入口

在仓库根目录执行下列命令可复现 PR 的资源检查。每次构建后检查本次输出，两次构建共用同一个工作目录。

```sh
make build-frontend BRAND=shubao
uv run python tools/check_brand_build.py shubao
make build-frontend
uv run python tools/check_brand_build.py mosswork
```

数豹基础镜像使用 `docker build -f docker/Dockerfile --build-arg MOSSWORK_BUILD_BRAND=shubao -t moss-server-base:shubao .`。企业后台构建以同品牌服务镜像作为 `MOSSWORK_APP_IMAGE`。原生客户端在已有完整打包命令上追加 `--brand shubao`，两个品牌分别指定独立输出父目录。正式品牌列表位于 `brands/release.json`，双品牌发行填写 `["mosswork", "shubao"]`。数豹正式附件带 `shubao-` 前缀，用随附的 `shubao-fetch-bundle.sh` 或 `shubao-install-moss-server.sh` 下载或部署；共同的校验文件名为 `SHA256SUMS.txt`。手动分支包解压后的部署命令见上文。
