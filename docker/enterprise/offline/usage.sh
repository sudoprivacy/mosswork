#!/usr/bin/env bash
# This helper never needs a site, root privileges or a Docker connection.
offline_help() {
  local action=$1
  echo "moss-server 多角色离线部署 · $action"
  case "$action" in
    start)
      echo '用法  sudo ./start.sh [--role worker] [--install-dir 目录]'
      echo '新站先用 sudo ./init.sh 从模板创建 config/site.env，编辑后启动。默认使用脚本所在目录。'
      echo '示例  sudo ./start.sh   或   sudo ./start.sh --role worker'
      echo '首次加入远端 Worker 时，请在 Control 上执行 sudo ./deploy.sh join-code。'
      echo '仅在隐藏输入提示中填写加入码，已登记节点直接复用本机身份。';;
    init)
      echo '用法  sudo ./init.sh [--install-dir 目录]'
      echo '可选。为本机生成配置模板，保留已有配置。编辑后执行 sudo ./start.sh。'
      echo '旧版分步初始化仍支持 --role 角色 --prepare-site 或 --migrate-only。';;
    join-code)
      echo '用法  sudo ./deploy.sh join-code [--install-dir 目录]'
      echo '在运行 Control 的主机生成一次性加入码，30 分钟内有效。'
      echo '执行机的 WORKER_JOIN_URL 应与显示的 Edge 接入地址相同。';;
    revoke-join-code)
      echo '用法  sudo ./deploy.sh revoke-join-code'
      echo '在 Control 主机按提示输入要撤销的未使用加入码。';;
    remove-worker)
      echo '用法  sudo ./deploy.sh remove-worker --node 节点名'
      echo '在 Control 主机移除已停止、没有工作区和在途任务的节点。原节点名不可复用。';;
    upgrade)
      echo '用法  sudo ./upgrade.sh --site [--preflight] [--install-dir 原安装目录]'
      echo '从同一批新包的解压目录在各主机分别执行，默认 /data/moss-server。'
      echo '先用 --preflight 预检备份空间，关闭外部写入后在所有角色主机发起升级。'
      echo '外部库仅在 Control 提示所有主机已停写后备份两库，核验后按提示确认。'
      echo '等待加入且尚未停服时可用 --site --abort --backup-id 原批次，先在 Control 操作。'
      echo '恢复原程序、配置、卷和双库后用 --site --finish-rollback --backup-id 原批次清理。';;
    stop)
      echo '用法  sudo ./stop.sh [--role worker] [--drain-timeout 秒] [--install-dir 目录]'
      echo '默认停止本机服务，排空 Worker 的默认等待时间为 300 秒。'
      echo '示例  sudo ./stop.sh --role worker    仅停止本机执行节点。';;
    status)
      echo '用法  sudo ./status.sh [--install-dir 目录]'
      echo '检查本机角色、容器和升级进度。在 Control 机同时查看节点状态。';;
    verify)
      echo '用法  sudo ./verify.sh [--install-dir 目录]'
      echo '检查当前版本所需镜像，必要时重新生成校验收据。日常启停无需手动运行。';;
    *)
      echo '用法  sudo ./deploy.sh [join-code|revoke-join-code|remove-worker|deploy|check|status|init|add-worker|configure-worker|recover-worker] [选项]'
      echo '新站在 config/site.env 配置角色并执行 sudo ./start.sh。'
      echo '示例  sudo ./deploy.sh join-code    在 Control 上生成加入码'
      echo '旧站  --role 角色[,角色]  --node 节点名  --install-dir 目录'
      echo '      --prepare-site  --defer-init  --migrate-only  --incarnation 代次';;
  esac
  case "$action" in
    start|deploy|init|check)
      echo 'ROLES 可选 pg、control、web、edge、communication、worker，多个用英文逗号连接。'
      echo 'app 表示四个应用角色，all-in-one 含数据库与 Worker，app,worker 使用外部库。'
      echo 'Worker 要求 WORKER_ID、WORKER_IP、WORKER_JOIN_URL 和业务库连接。';;
  esac
}
