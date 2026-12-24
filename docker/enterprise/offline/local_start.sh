#!/usr/bin/env bash
runtime_env_file() {
  local root=$1 name other
  [[ ! -L $root/.runtime && ! -L $root/.runtime/.env ]] || die '运行配置路径不能使用软链接。'
  for name in .env site.env; do
    if [[ -L $root/$name ]]; then
      other=site.env
      if [[ $name == site.env ]]; then other=.env; fi
      [[ $(readlink "$root/$name") == "$other" && ! -L $root/$other && -f $root/$other ]] ||
        die "请核对旧站配置链接 $root/$name"
    elif [[ -e $root/$name && ! -f $root/$name ]]; then
      die "站点配置必须是普通文件 $root/$name"
    fi
  done
  if [[ -e $root/.runtime/.env ]]; then
    [[ -f $root/.runtime/.env ]] || die '运行配置必须是普通文件。'
    printf '%s\n' "$root/.runtime/.env"
  elif [[ -e $root/.runtime/issued.env ]]; then
    [[ -f $root/.runtime/issued.env ]] || die '原签发配置必须是普通文件。'
    printf '%s\n' "$root/.runtime/issued.env"
  elif [[ ! -e $root/.env && -f $root/site.env ]]; then
    printf '%s\n' "$root/site.env"
  else
    printf '%s\n' "$root/.env"
  fi
}

# VERSION can be replaced by tar. Never infer a fresh install from a missing
# release when the site already has a deployment record.
require_installed_version() {
  local actual expected message
  message="安装版本与当前包不一致或记录缺失。请保留原数据，从独立新包目录执行 sudo ./upgrade.sh --site --install-dir $prefix"
  if [[ -e $prefix/.active-version || -e $site/installed.json || -e $site/.installed ||
        -e $site/pending-render.json || -e $site/.install-version ]]; then
    actual=$(cat "$base/VERSION") || die "$message"
    if [[ -s $site/.install-version && ! -e $site/installed.json && ! -e $prefix/.active-version ]]; then
      expected=$(cat "$site/.install-version") || die "$message"
      [[ $actual == "$expected" ]] || die '首装未完成，请恢复首次使用的同一版本包后再启动。'
      return
    fi
    local active
    active=$(active_release "$prefix") || die "$message"
    expected=$(cat "$active/VERSION") || die "$message"
    [[ $actual == "$expected" && $active == "$prefix/releases/$expected" ]] || die "$message"
    if [[ ! -L $prefix/current ]]; then
      [[ -s $prefix/VERSION && $(cat "$prefix/VERSION") == "$expected" ]] || die "$message"
    fi
  fi
}

# Called with the deployment lock held by deploy.sh.
control_execution() {
  [[ -s $site/docker-compose.yml && -s $site/installed.json ]] ||
    die '请先在 Control 所在机启动应用。'
  docker compose --env-file "$envfile" -f "$site/docker-compose.yml" -p "moss-$project" \
    exec -T control mosswork execution "$@"
}

manage_enrollment() {
  local code declared
  [[ -s $envfile && ! -e $site/.upgrade-state ]] || die '请在已完成安装的 Control 主机操作。'
  declared=$(installed_roles "$site/installed.json" "$envfile") || die '无法读取已安装角色，请检查安装记录。'
  [[ " ${declared//$'\n'/ } " == *' control '* ]] || die '本机未部署 Control，请在 Control 主机执行该命令。'
  project=$(sed -n 's/^SITE_ID=//p' "$envfile")
  case "$action" in
    join-code)
      echo '请核对 Edge 节点接入地址；加入码限一次使用，30 分钟内有效。'
      control_execution join-code --display;;
    revoke-join-code)
      read -rs -p '请输入要撤销的加入码：' code || die '请从标准输入提供加入码。'
      printf '\n'
      printf '%s\n' "$code" | control_execution revoke-join-code;;
    remove-worker)
      [[ -n $node ]] || die '请通过 --node 指定要移除的节点。'
      control_execution remove-worker --node "$node";;
  esac
}

worker_request() {
  local -a args=(--rm -i --pull never --network host --user 0 --cap-drop ALL --cap-add DAC_OVERRIDE --cap-add CHOWN
    -e PYTHONDONTWRITEBYTECODE=1 -v "$site:/site" -v "$release:/bundle:ro" --entrypoint python)
  docker run "${args[@]}" "$app" /bundle/compose/worker_join.py "$@"
}

# A converted host still uses the original signed grants. Control and Edge
# may be down during a restart, so only the Worker batch sends quota updates.
apply_issued_config() {
  local declared name running live='' validate=1 url host edge
  local -a network=(--network none)
  [[ ! -L $prefix/config && ! -L $prefix/config/site.env && -f $prefix/config/site.env ]] ||
    die '请恢复升级生成的 config/site.env。'
  chmod 600 "$prefix/config/site.env"
  declared=$(installed_roles "$site/installed.json" "$envfile") || die '无法核对本机角色。'
  while IFS= read -r name; do
    case $name in ''|pg|communication|control|web|edge) continue;; esac
    running=$(service_ids -q "$name")
    if [[ -n $running ]]; then live+=${live:+,}$name; fi
  done <<< "$declared"
  if selected worker; then
    validate=0
    network=(--network host)
    url=$(setting CONTROL_URL)
    edge=$(setting EDGE_IP)
    if [[ $url =~ ^https://([a-zA-Z0-9.-]+)(:[0-9]+)?/?$ ]]; then
      host=${BASH_REMATCH[1]}
      if [[ $host != "$edge" ]]; then network+=(--add-host "$host:$edge"); fi
    fi
  fi
  docker run --rm --pull never "${network[@]}" --user 0 --cap-drop ALL --cap-add DAC_OVERRIDE --cap-add CHOWN \
    -e LIVE_WORKERS="$live" -e VALIDATE_ONLY="$validate" -e PYTHONDONTWRITEBYTECODE=1 \
    -v "$site:/site" -v "$prefix/config:/operator:ro" -v "$release:/bundle:ro" \
    --entrypoint python "$app" /bundle/compose/legacy_config.py
  envfile=$(runtime_env_file "$site")
  [[ $envfile == "$site/.runtime/.env" && -s $envfile ]] || die '旧站运行配置未生成。'
}

# Record only a digest. A changed configuration, missing role, restart, or
# interrupted render must go through the regular checks again.
running_snapshot() {
  local ids
  [[ -s $site/installed.json && ! -e $site/pending-render.json ]] || return 1
  ids=$(docker ps -aq --no-trunc --filter "label=com.docker.compose.project=moss-$project" \
    --filter 'label=com.docker.compose.oneoff=False' | sort) || return 1
  [[ -n $ids ]] || return 1
  local -a files=("$site/config/site.env" "$envfile" "$site/installed.json" "$site/storage.json"
    "$site/docker-compose.yml" "$site/site.fingerprint" "$site/secrets/local.json" "$release/SHA256SUMS")
  local file
  for file in "$site/secrets/worker.json" "$site/secrets/im-identity" "$site/tls/"*.pem; do
    if [[ -f $file ]]; then files+=("$file"); fi
  done
  {
    sha256sum -- "${files[@]}" || return 1
    docker inspect -f '{{.Id}} {{.State.StartedAt}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' $ids |
      awk '$3!="running" || $4!="healthy" {exit 1} {print}'
  } | sha256sum | cut -d' ' -f1
}

start_from_config() {
  local configured fixed worker=false control=false code='' snapshot live=0 previous running
  [[ -z $requested_role || $requested_role == worker ]] || die '请用 ROLES 配置本机角色，或指定 --role worker。'
  [[ ! -L $site/config && -f $site/config/site.env && ! -L $site/config/site.env && ! -L $envfile ]] ||
    die '请检查 config/site.env。新站可执行 sudo ./init.sh 生成后编辑，旧站请恢复原配置。'
  [[ ! -e $site/.upgrade-state ]] || die '上次升级未完成，请使用原升级包续跑。'
  if [[ ! -s $site/installed.json && ! -s $site/pending-render.json ]]; then
    [[ ! -e $site/installed.json && ! -e $site/docker-compose.yml && ! -e $site/compose.json &&
       ! -e $site/data/pg/PG_VERSION && ! -e $site/data/.moss-site && ! -e $site/.installed ]] ||
      die '已有安装痕迹但安装记录缺失，请核对原目录和数据卷。'
  fi
  chmod 600 "$site/config/site.env"
  stage_release
  if [[ ! -e $site/installed.json && ! -e $site/.install-version ]]; then
    write_record "$site/.install-version" "$version"
  fi
  if [[ -z $requested_role && -s $site/.installed && -s $envfile ]]; then
    project=$(sed -n 's/^SITE_ID=//p' "$envfile")
    if snapshot=$(running_snapshot) && [[ $snapshot == "$(cat "$site/.installed")" ]]; then
      echo '本机配置未变，所有服务运行正常。'
      return
    fi
  fi
  echo '检查本机部署配置和应用管理镜像'
  data=$site
  prepare_images management
  if [[ -s $envfile ]]; then
    previous=$(sed -n 's/^WORKER_ID=//p' "$envfile")
    if [[ -n $previous ]]; then
      project=$(sed -n 's/^SITE_ID=//p' "$envfile")
      running=$(docker ps -q --filter "label=com.docker.compose.project=moss-$project" \
        --filter "label=com.docker.compose.service=$previous" --filter 'label=com.docker.compose.oneoff=False')
      if [[ -n $running ]]; then live=1; fi
    fi
  fi
  docker run --rm --pull never --network none --user 0 --cap-drop ALL --cap-add DAC_OVERRIDE --cap-add CHOWN \
    -e HOST_SITE="$site" -e LIVE_WORKER="$live" -e PYTHONDONTWRITEBYTECODE=1 -v "$site:/site" -v "$release:/bundle:ro" \
    --entrypoint python "$app" /bundle/compose/local_config.py
  envfile=$(runtime_env_file "$site")
  grep -qsx 'LOCAL_CONFIG=1' "$envfile" || die '本机运行配置未生成，请检查 config/site.env。'
  project=$(sed -n 's/^SITE_ID=//p' "$envfile")
  configured=$(sed -n 's/^ROLES=//p' "$envfile")
  node=$(sed -n 's/^WORKER_ID=//p' "$envfile")
  [[ -n $configured && -n $project ]] || die '本机配置缺少 SITE_ID 或 ROLES'
  [[ ,$configured, == *,worker,* ]] && worker=true
  [[ ,$configured, == *,control,* ]] && control=true
  if [[ $requested_role == worker ]]; then
    $worker || die '本机未配置 Worker'
    configured=worker
  fi
  fixed=,$configured,
  fixed=${fixed/,worker,/,}
  fixed=${fixed#,}
  fixed=${fixed%,}
  export MOSS_DEPLOY_LOCK_HELD=1
  if [[ -n $fixed ]]; then
    echo "准备本机服务 $fixed"
    bash "$release/deploy.sh" --install-dir "$prefix" --role "$fixed"
  fi
  if $worker; then
    [[ -n $node ]] || die '缺少节点名 WORKER_ID'
    if [[ -s $site/secrets/worker.json ]]; then
      worker_request resume
    elif $control; then
      echo '正在登记本机 Worker'
      control_execution join-code | worker_request local
    else
      echo "首次登记节点 $node。请在 Control 机执行 sudo ./deploy.sh join-code。"
      if [[ -t 0 ]]; then
        read -rs -p '请输入一次性加入码：' code
        printf '\n'
      else
        read -r code || die '需要从标准输入提供加入码'
      fi
      printf '%s\n' "$code" | worker_request join
      unset code
    fi
    bash "$release/deploy.sh" --install-dir "$prefix" --role worker --node "$node"
  fi
  if [[ -z $requested_role ]]; then
    snapshot=$(running_snapshot) || die '本机服务尚未全部就绪，请检查 sudo ./status.sh。'
    write_record "$site/.installed" "$snapshot"
  fi
  echo '本机服务已就绪。执行 sudo ./status.sh 查看状态。'
}
