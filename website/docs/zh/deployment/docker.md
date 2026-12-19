# Docker 部署

本页是官网部署入口。完整的服务准备、首次安装、升级、备份和恢复步骤请查看仓库中的[企业部署与恢复文档](https://github.com/sudoprivacy/mosswork/tree/main/docker/enterprise)。

## 基本流程

```text
准备 Linux 主机
    ↓
安装 Docker Engine 和 Compose
    ↓
启动 moss-server
    ↓
初始化管理员和模型
    ↓
分配员工资源并连接客户端
```

## 部署前确认

- 服务端运行在 Linux amd64 环境
- Docker Engine 和 Docker Compose 可用
- 企业网络允许客户端访问服务地址
- 已准备模型服务和凭据
- 已规划数据卷、备份和恢复策略

生产环境部署前，请先阅读完整的部署与恢复文档。
