# 分支离线部署包下载方案

本方案适用于在 GitHub Actions 选择分支、使用默认参数构建 Linux amd64 单机部署包。沿用原安装器的文件名和升级命令，按文件大小和用途拆成五个独立下载项。下表以 `v0.0.18` 为例，下载项显示名沿用版本、架构和运行编号，方便从同一次构建取齐文件。

| Actions 下载项简称 | 解压后的文件 | 内容 |
| --- | --- | --- |
| scripts | `install-moss-server.sh`、`SHA256SUMS.txt` | 安装入口和本次部署文件的校验清单 |
| deploy | `moss-server-deploy-v0.0.18.tar.gz` | Compose 配置和部署脚本 |
| images | `moss-server-images-v0.0.18-linux-amd64.tar.gz` | 原有三个业务镜像：`moss-server:0.0.18`、`moss-enterprise:0.0.18`、`moss-server-im:0.0.18` |
| postgres | `moss-server-postgres-v0.0.18-linux-amd64.tar.gz` | 独立数据库镜像 `postgres:17.11-bookworm` |
| clients | `mosswork-client-updates-v0.0.18.tar.gz` | 本次构建的 Windows 和 macOS 安装器 |

## 构建与部署

1. 复用工作流已有的两次镜像导出。一次导出三个业务镜像，另一次单独导出 PostgreSQL。业务镜像归档如果触发现有 2 GiB 分卷规则，所有分卷和原有的 `.parts` 文件仍归入同一个 images 下载项。
2. 分支组装阶段为部署文件生成一份 `SHA256SUMS.txt`，与安装入口放在一起。移除拆包引入的 `IMAGE-IDS.txt`、`CLIENT-SHA256.txt` 和 `BUILD-INFO.txt`。构建编号从 Actions 下载项名称获取。
3. 安装入口和包内 `deploy.sh` 恢复拆包前的完整部署流程，包括原有的归档校验、镜像加载、客户端解压和 Compose 升级。撤回拆包引入的按组件部署参数、客户端清单和发布目录切换，保留主线部署修复和活动配置。正式标签走现有 Release 发布流程。

## 现场操作

全新离线安装下载五项，解压到同一目录后执行 `sudo bash install-moss-server.sh --offline`。升级现有安装下载 scripts、deploy、images 和 clients。若现场 Docker 已有对应 Linux amd64 的 `postgres:17.11-bookworm` 镜像，可以省去 postgres 下载项。客户端归档列在原安装器读取的校验清单中，完整升级也需要这个文件。

在同一次构建的文件所在目录升级现有现场安装：

```bash
sudo bash install-moss-server.sh --offline --upgrade --install-dir /data/moss-server
```

## 实施后验收

- 核对五个下载项的文件列表和总校验清单。用 Docker 读取归档，确认业务包加载三个业务镜像，数据库包加载指定 PostgreSQL 镜像。
- 在空 Docker 环境用全部五项完成离线首装。在已有 PostgreSQL 镜像的旧部署上省去 postgres 包，使用原命令升级。
- 覆盖已经使用过带拆包校验脚本的现场配置。升级后验证活动券码数据、现有配置和网页版的两个客户端实际下载入口。
