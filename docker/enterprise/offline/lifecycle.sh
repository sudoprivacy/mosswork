#!/usr/bin/env bash
# Shared by start.sh, stop.sh, status.sh, upgrade.sh and verify.sh.
die() { echo "$*" >&2; exit 1; }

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

# Always use the helper shipped with the invoking scripts. Older installed
# releases have images.tsv but no checker and may need it even for status.
verified_image() {
  local root=$1 kind=$2
  shift 2
  "$base/compose/image-check" --cache "$site/.image-checks" "$@" "$root/images.tsv" "$kind"
}

check_bundle_images() {
  local source=$1 kind
  for kind in app im pg edge; do
    verified_image "$source" "$kind" --optional >/dev/null || die "Cannot verify target image: $kind"
  done
}

# Fast check first; fall back to the one-time digest verification so the
# receipt exists afterwards. Prints the verified image ID on both paths.
# Never called from status.
verified_or_record() {
  local id
  if id=$(verified_image "$@" --fast 2>/dev/null) && [[ -n $id ]]; then
    printf '%s\n' "$id"
  else
    verified_image "$@"
  fi
}

# Recreate missing receipts for every image this host needs. Runs at the
# upgrade and verify entries so later fast-only checks (start, stop, site
# preflight) never fail on a host whose receipts were lost.
verify_release_images() {
  local root=$1 kind id
  local -a kinds=(app)
  if [[ " ${roles[*]} " == *' communication '* || " ${roles[*]} " == *' control '* ]]; then
    kinds+=(im)
  fi
  if [[ " ${roles[*]} " == *' pg '* ]]; then kinds+=(pg); fi
  if [[ " ${roles[*]} " == *' edge '* ]]; then kinds+=(edge); fi
  for kind in "${kinds[@]}"; do
    id=$(verified_or_record "$root" "$kind") && [[ -n $id ]] || die "Cannot verify $kind image from $root"
  done
}

# Accurate uncompressed size of a bundled image archive. New bundles record it
# in images/sizes.tsv at packaging time; older bundles without that record
# fall back to decompressing the archive once.
bundle_image_bytes() {
  local root=$1 kind=$2 bytes=''
  if [[ -f $root/images/sizes.tsv ]]; then
    bytes=$(awk -v k="$kind" '$1 == k && $2 ~ /^[0-9]+$/ && $2 + 0 > 0 { print $2; exit }' "$root/images/sizes.tsv")
  fi
  if [[ -z $bytes ]]; then
    [[ -f $root/images/$kind.tar.gz ]] || die "Missing $root/images/$kind.tar.gz; use the original offline bundle"
    bytes=$(gzip -dc -- "$root/images/$kind.tar.gz" | wc -c | tr -d '[:space:]')
  fi
  [[ $bytes =~ ^[0-9]+$ && $bytes -gt 0 ]] || die "Cannot measure $root/images/$kind.tar.gz"
  printf '%s\n' "$bytes"
}

# Role names recorded for this host in installed.json, without Python or Docker.
installed_roles() {
  "$base/compose/image-check" --installed-roles "$1" "$2"
}

# Roles already recorded on this host's Compose containers; lets status report
# without starting a temporary container from the app image.
container_roles() {
  local ids id role
  local -a found=() ordered=()
  ids=$(docker ps -aq --no-trunc --filter "label=com.docker.compose.project=$project" \
      --filter 'label=com.docker.compose.oneoff=False') || return 1
  for id in $ids; do
    role=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$id") || return 1
    [[ -n $role && " ${found[*]} " != *" $role "* ]] && found+=("$role")
  done
  for role in pg communication control web edge; do
    [[ " ${found[*]} " == *" $role "* ]] && ordered+=("$role")
  done
  for role in "${found[@]}"; do
    case $role in pg|communication|control|web|edge) ;; *) ordered+=("$role");; esac
  done
  printf '%s\n' "${ordered[@]}"
}

active_release() {
  local root=$1 version
  if [[ -L $root/current ]]; then
    realpath -e -- "$root/current"
    return
  fi
  local marker=$root/VERSION
  if [[ -e $root/.active-version || -L $root/.active-version ]]; then marker=$root/.active-version; fi
  [[ -f $marker && ! -L $marker ]] || return 1
  version=$(cat "$marker")
  [[ $version =~ ^v[0-9A-Za-z._-]+([+]worker[.][0-9a-f]{7,64})?$ &&
     -d $root/releases/$version && ! -L $root/releases/$version ]] || return 1
  printf '%s\n' "$root/releases/$version"
}

# Only replace an entry shipped with this release or the active one. An
# interrupted switch may already have installed some of the new scripts.
check_entry() {
  local prefix=$1 target=$2 item=$3 entry=$1/$3 active
  if [[ -L $entry ]]; then
    [[ $(readlink "$entry") == "current/$item" ]] && return 0
  elif [[ ! -e $entry ]]; then
    return 0
  elif [[ -f $entry ]]; then
    if [[ -n $target && $target != "$prefix" ]] && cmp -s "$entry" "$target/$item"; then return 0; fi
    if active=$(active_release "$prefix") && cmp -s "$entry" "$active/$item"; then return 0; fi
  fi
  die "Refusing to replace $entry. Move it aside and retry."
}

check_entries() {
  local prefix=$1 target=$2 file
  for file in "$target"/*.sh "$target/VERSION"; do
    check_entry "$prefix" "$target" "${file##*/}"
  done
}

# Older installations may already have a local script under this new name.
verify_script_link() {
  local entry=$1/verify.sh
  check_entry "$1" "${release:-}" verify.sh
  if [[ $2 == install && ! -e $entry && ! -L $entry ]]; then ln -sT current/verify.sh "$entry"; fi
}

activate_release() {
  local prefix=$1 site=$2 release=$3 item
  [[ -x $release/verify.sh ]] || die 'Missing management script verify.sh'
  if [[ -f $release/compose/local_config.py ]]; then
    local file temp
    check_entries "$prefix" "$release"
    if [[ $site != "$prefix" ]]; then
      write_record "$prefix/.site-dir" "$site"
      for item in .env docker-compose.yml installed.json deploy.lock; do
        if [[ -L $prefix/$item && $(readlink "$prefix/$item") == "$site/$item" ]]; then
          rm -- "$prefix/$item"
        fi
      done
    fi
    for file in "$release"/*.sh "$release/VERSION"; do
      item=${file##*/}
      temp=$(mktemp "$prefix/.$item.XXXXXX")
      if [[ $item == VERSION ]]; then
        install -m 644 "$file" "$temp"
      else
        install -m 755 "$file" "$temp"
      fi
      mv -Tf -- "$temp" "$prefix/$item"
    done
    if [[ -L $prefix/current ]]; then rm -- "$prefix/current"; fi
    write_record "$prefix/.active-version" "$(cat "$release/VERSION")"
    return
  fi
  verify_script_link "$prefix" install
  if [[ $prefix != "$site" ]]; then
    for item in .env docker-compose.yml installed.json deploy.lock; do
      ln -sfnT "$site/$item" "$prefix/$item"
    done
  fi
  for item in deploy.sh init.sh start.sh stop.sh status.sh upgrade.sh; do
    [[ -x $release/$item ]] || die "Missing management script $item"
    ln -sfnT "current/$item" "$prefix/$item"
  done
  ln -sfnT "$release" "$prefix/.current-next"
  mv -Tf -- "$prefix/.current-next" "$prefix/current"
}

usage() {
  if [[ -f $base/usage.sh ]]; then
    source "$base/usage.sh"
    offline_help "$action"
    return
  fi
  local extra=''
  case $action in
    stop) extra=' [--drain-timeout SECONDS]';;
    upgrade) extra=' --site [--preflight | --backup-id ID [--abort | --finish-rollback]] [--drain-timeout SECONDS]';;
  esac
  echo "Usage: $action.sh [--install-dir PATH]$extra"
}

# Run metadata checks without requiring Python, jq or a database client on the host.
package_tool() {
  local -a mounts=()
  while [[ $1 == -v ]]; do mounts+=("$1" "$2"); shift 2; done
  docker run --rm -i --pull never --network none --read-only --user 0 --cap-drop ALL \
    "${mounts[@]}" --entrypoint python "$app" - "$@" < "$helpers/lifecycle_package.py"
}

owned_containers() {
  local ids id info owner role config configs_real oneoff
  ids=$(docker ps -aq --no-trunc --filter "label=com.docker.compose.project=$project")
  for id in $ids; do
    info=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}|{{index .Config.Labels "com.docker.compose.project.config_files"}}|{{index .Config.Labels "com.docker.compose.oneoff"}}' "$id")
    IFS='|' read -r owner role config oneoff <<< "$info"
    [[ $owner == "$project" && $config == /* && $config != *,* ]] || die "Unverified Compose ownership: $id"
    configs_real=$(realpath -m -- "$config")
    [[ $configs_real == "$model" || $configs_real == "$site/compose.json" || $configs_real == "$site/docker-compose.yml" ]] ||
      die "Project $project also belongs to $config; refusing to manage $id"
    if [[ $oneoff == False ]]; then
      [[ " ${roles[*]} " == *" $role "* ]] || die "Unrecorded service $role in project $project"
    fi
  done
}

service_id() {
  local id
  id=$(docker ps -aq --no-trunc --filter "label=com.docker.compose.project=$project" \
    --filter "label=com.docker.compose.service=$1" --filter 'label=com.docker.compose.oneoff=False') || return 1
  [[ -z $id || $id =~ ^[a-f0-9]{64}$ ]] || die "Ambiguous service $1 in project $project"
  printf '%s\n' "$id"
}

write_record() {
  local temp
  temp=$(mktemp "$1.XXXXXX")
  printf '%s\n' "$2" > "$temp"
  mv -f -- "$temp" "$1"
}

clear_abort_request() {
  local marker=$site/.upgrade-abort
  if [[ -f $marker && ! -L $marker && $(cat "$marker") == "$1" ]]; then
    rm -f -- "$marker"
  fi
}

stop_workers() {
  local role id receipt file
  for role in "${workers[@]}"; do
    id=$(service_id "$role")
    [[ -n $id ]] || die "Missing original worker $role; restore its container and stop evidence"
    file=$site/.stopped-$role
    receipt=''
    if [[ -f $file ]]; then receipt=$(cat "$file"); fi
    receipt=$("${compose[@]}" run --rm --no-deps -T --entrypoint python "$role" \
      - "$project" "$id" "$receipt" "$timeout" < "$helpers/lifecycle_worker.py")
    write_record "$file" "$receipt"
  done
}

stop_services() {
  local role id
  for role in "$@"; do
    [[ " ${roles[*]} " == *" $role "* ]] || continue
    id=$(service_id "$role")
    if [[ -n $id && $(docker inspect -f '{{.State.Status}}' "$id") != exited ]]; then
      docker stop "$id"
    fi
  done
}

stop_local() {
  stop_workers
  stop_services edge web control communication pg
}

restore_local() {
  local installer=$1 joined worker
  local -a cmd=(bash "$installer" --install-dir "$prefix")
  export MOSS_DEPLOY_LOCK_HELD=1
  if [[ $site != "$prefix" ]]; then
    export MOSS_SITE_DIR="$site" MOSS_RELEASE_DIR="$prefix"
  else
    unset MOSS_SITE_DIR MOSS_RELEASE_DIR
  fi
  if ((${#services[@]})); then
    joined=$(IFS=,; echo "${services[*]}")
    "${cmd[@]}" --role "$joined"
  fi
  for worker in "${workers[@]}"; do
    "${cmd[@]}" --role worker --node "$worker"
  done
}

upgrade_local() {
  local source digest version phase=stop record target conversion='' migrate_runtime=false
  $site_upgrade || die '请从独立的新包目录执行 sudo ./upgrade.sh --site'
  source=$(realpath -e -- "$bundle")
  [[ -d $source ]] || die '请从独立的新包目录执行升级'
  if [[ -f $source/compose/local_config.py ]]; then
    check_entries "$prefix" "$source"
  else
    verify_script_link "$prefix" check
  fi
  version=$(package_tool -v "$source:/bundle:ro" verify-index /bundle "$current_version")
  target="$prefix/releases/$version"
  if [[ -d $target ]]; then
    cmp -s "$source/SHA256SUMS" "$target/SHA256SUMS" || die "Different content already installed for $version"
  fi
  # A tag collision would make the deployment fail even with a valid offline archive.
  check_bundle_images "$source"
  digest=$(sha256sum "$source/SHA256SUMS"); digest=${digest%% *}
  export MOSS_VERIFIED_BUNDLE="$digest"
  if $site_upgrade && [[ -f $source/compose/local_config.py && -L $prefix/current ]]; then
    conversion=$site/.upgrade-config-$digest
    [[ ! -L $conversion && ! -L $prefix/config && ! -L $prefix/config/site.env ]] ||
      die "请检查 $prefix/config 和升级暂存目录，不能使用软链接"
    migrate_runtime=true
  elif [[ -z ${cleanup:-} && -f $source/compose/legacy_config.py && -f $site/.dynamic-workers ]] &&
       ! grep -qx 'LOCAL_CONFIG=1' "$settings"; then
    # Earlier upgrades already adopted the Workers and removed current, but
    # still used a root .env. Move only the files, never re-import the grants.
    [[ ! -L $site/.dynamic-workers && ! -L $prefix/config && ! -L $prefix/config/site.env &&
       -s $prefix/config/site.env && -f $prefix/config/site.env ]] ||
      die "请核对原站点标记并恢复 $prefix/config/site.env"
    migrate_runtime=true
  fi
  record="$digest ${roles[*]}"
  if [[ -n ${cleanup:-} ]]; then
    [[ -s $journal && ! -L $journal && -s $site/.upgrade-backup && ! -L $site/.upgrade-backup &&
       $(cat "$site/.upgrade-backup") == "$digest $backup_id" && $version != "$current_version" ]] ||
      die "请使用升级时的原安装目录、新包和 --backup-id，对照 .upgrade-backup 核实批次"
  fi
  if [[ -f $journal ]]; then
    read -r phase saved < "$journal"
    [[ -z ${cleanup:-} || $phase != activate ]] || die '已进入激活阶段，请按整站备份恢复'
    if $site_upgrade && [[ $saved == "$record" && $phase == activate && -d $target ]]; then
      if $preflight; then
        echo "Activation pending: $project ($version)"
      else
        finish_upgrade
      fi
      return
    fi
    [[ $saved == "$record" && ( $phase == stop || $phase == restore ) ]] ||
      die "Resume the original release and local roles recorded in $journal"
  elif [[ $version == "$current_version" ]]; then
    if $site_upgrade; then
      echo "Already installed: $version. Check status.sh before reopening traffic."
      return
    fi
    # A completed release can be retried without draining a ready worker again.
    phase=restore
  fi
  source "$base/site_upgrade.sh"
  source "$base/upgrade_files.sh"
  run_site_upgrade
}

prepare_legacy_runtime() {
  local source=$1 resolved runtime=$site/.runtime issued effective
  issued=$runtime/issued.env
  effective=$runtime/.env
  if [[ -f $issued ]]; then source=$issued; fi
  resolved=$(realpath -e -- "$source") || die '无法读取原签发配置'
  [[ $resolved == "$site"/* ]] || die '原签发配置必须位于站点目录内'
  [[ ! -L $runtime && ! -L $issued && ! -L $effective ]] ||
    die '运行配置路径不能使用软链接。'
  install -d -m 0700 "$runtime"
  if [[ -e $issued ]]; then
    cmp -s "$resolved" "$issued" || die '原签发配置已变化，请恢复原升级批次'
  else
    install -m 0600 "$resolved" "$issued"
  fi
  if [[ ! -e $effective ]]; then install -m 0600 "$issued" "$effective"; fi
}

retire_legacy_runtime_files() {
  local path
  for path in "$site/.env" "$site/site.env"; do
    if [[ -L $path ]]; then
      rm -f -- "$path"
    elif [[ -f $path ]] && cmp -s "$path" "$site/.runtime/issued.env"; then
      rm -f -- "$path"
    fi
  done
}

finish_upgrade() {
  # The symlink change and removal of the journal are separate filesystem operations.
  if $site_upgrade; then write_record "$journal" "activate $record"; fi
  if [[ -n ${conversion:-} ]]; then
    [[ -s $conversion/site.env ]] || die '缺少本次升级的配置转换记录，请恢复原批次'
    install -d -m 0700 "$prefix/config"
    if [[ -e $prefix/config/site.env || -L $prefix/config/site.env ]]; then
      [[ ! -L $prefix/config/site.env ]] && cmp -s "$conversion/site.env" "$prefix/config/site.env" ||
        die "拒绝覆盖 $prefix/config/site.env，请先核对文件归属"
    else
      install -m 0600 "$conversion/site.env" "$prefix/config/site.env"
    fi
  fi
  if $migrate_runtime; then prepare_legacy_runtime "$settings"; fi
  activate_release "$prefix" "$site" "$target"
  [[ $(active_release "$prefix") == "$target" ]] || die "Installer did not activate $version"
  if $migrate_runtime; then retire_legacy_runtime_files; fi
  if [[ -s $site/.upgrade-backup ]]; then
    local prior saved_id
    read -r prior saved_id < "$site/.upgrade-backup"
    if [[ $prior == "$digest" ]]; then clear_abort_request "$digest $saved_id"; fi
  fi
  rm -- "$journal"
  if [[ -n ${conversion:-} ]]; then rm -- "$conversion/site.env"; rmdir "$conversion"; fi
  echo "Ready: $project ($version)"
}

lifecycle_main() {
  local action=$1 invoked base helpers prefix site model settings record release project current_version app
  local bundle='' timeout=300 journal text role id explicit='' declared='' missing='' extra='' declared_set=''
  local selected_role='' arg
  local site_upgrade=false preflight=false backup_id='' cleanup=''
  local -a compose roles=() workers=() services=()
  shift
  umask 077
  unset MOSS_SITE_UPGRADE_BACKUP_ID MOSS_SITE_MIGRATED MOSS_SITE_INTERNAL_EDGE MOSS_VERIFIED_BUNDLE
  invoked=$(cd -- "$(dirname -- "$0")" && pwd -P)
  base=$(dirname -- "$(realpath -- "$0")")
  for arg in "$@"; do
    case $arg in -h|--help) usage; return;; esac
  done
  helpers=$base/compose
  while (($#)); do
    case $1 in
      --install-dir) explicit=${2:?Missing install directory}; shift 2;;
      --role) [[ $action == start || $action == stop ]] || die '仅启停支持 --role'
        selected_role=${2:?--role 需要角色名称}; shift 2;;
      --site) [[ $action == upgrade ]] || die 'Unexpected --site'; site_upgrade=true; shift;;
      --preflight) preflight=true; shift;;
      --backup-id) backup_id=${2:?Missing backup ID}; shift 2;;
      --bundle) die '已停用 --bundle，请从独立的新包目录执行 sudo ./upgrade.sh --site';;
      --abort|--finish-rollback)
        [[ -z $cleanup ]] || die '请选择一种清理方式'
        cleanup=${1#--}; shift;;
      --drain-timeout) [[ $action == stop || $action == upgrade ]] || die 'Unexpected --drain-timeout'
        timeout=${2:?Missing timeout}; shift 2;;
      *) usage >&2; die "未知参数 $1";;
    esac
  done
  if [[ -n $cleanup ]]; then
    [[ $site_upgrade == true && $preflight == false && $backup_id =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$ ]] ||
      die '请使用 --site 和 --backup-id 指定原批次，清理不能与 --preflight 同时执行'
  fi
  if $site_upgrade; then
    [[ -z $bundle ]] || die 'Run --site from the extracted target bundle without --bundle'
    bundle=$base
    for item in site_upgrade.sh upgrade_files.sh compose/{image-check,upgrade_host.py,legacy_config.py,upgrade_sync.py,upgrade_database.py,site_backup.py,site_migration.py,migrate_resources.py}; do
      [[ -s $base/$item ]] || die "Missing site upgrade tool: $item"
    done
  elif $preflight || [[ -n $backup_id ]]; then
    die 'Use --preflight or --backup-id with --site'
  fi
  [[ $action != upgrade || -n $bundle ]] || { usage >&2; exit 2; }
  [[ $timeout =~ ^[0-9]+$ ]] || die 'Use a non-negative drain timeout in seconds'
  [[ $EUID == 0 && $(uname -s) == Linux ]] || die 'Run with sudo on the Linux Docker host'
  prefix=${explicit:-/data/moss-server}
  if [[ -z $explicit && ( -f $invoked/installed.json || -f $invoked/.site-dir ) ]]; then prefix=$invoked; fi
  prefix=$(realpath -e -- "$prefix")
  site=$prefix
  if [[ -f $prefix/.site-dir && ! -L $prefix/.site-dir ]]; then
    site=$(realpath -e -- "$(cat "$prefix/.site-dir")")
  elif [[ -f $prefix/installed.json ]]; then
    site=$(dirname -- "$(realpath -e -- "$prefix/installed.json")")
  elif [[ $prefix == "${MOSS_RELEASE_DIR:-/opt/moss-server}" ]]; then
    site=$(realpath -e -- "${MOSS_SITE_DIR:-/etc/mosswork}")
  fi
  record=$site/installed.json
  [[ -f $record && ( -L $prefix/current || -f $prefix/VERSION ) ]] ||
    die "未识别到多角色离线安装记录 $prefix。独立安装器站点请沿用原升级入口。"
  if $site_upgrade; then
    [[ -s $site/site.fingerprint && ! -L $site/site.fingerprint && $base != "$prefix" ]] ||
      die "请从独立的新包目录升级，并核对旧站身份及存储记录。独立安装器站点请沿用原升级入口。"
  fi
  unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_PROFILES COMPOSE_ENV_FILES
  export DOCKER_HOST=unix:///var/run/docker.sock COMPOSE_IGNORE_ORPHANS=true
  if [[ -f $base/local_start.sh ]]; then source "$base/local_start.sh"; fi
  settings=$(runtime_env_file "$site")
  exec 9>>"$site/deploy.lock"
  if $site_upgrade || [[ $action == status ]]; then
    local lock_mode=-x
    if [[ $action == status ]]; then lock_mode=-s; fi
    if ! flock -n "$lock_mode" 9; then
      if [[ $cleanup == abort && -f $site/.upgrade-backup && -f $site/.upgrade-state &&
            ! -e $site/upgrade-backups/$backup_id/progress ]]; then
        local request phase running_digest running_roles
        read -r phase running_digest running_roles < "$site/.upgrade-state"
        declared=$(installed_roles "$record" "$settings") || die '无法核实本机角色，拒绝中止运行中的升级'
        [[ " ${declared//$'\n'/ } " == *' control '* && " $running_roles " == *' control '* ]] ||
          die '请先在 Control 主机中止该批次，等本机升级进程退出后再清理。若 Control 尚未加入，请核对各机 .upgrade-backup，等待进程最多保留一小时。'
        request=$(sha256sum "$base/SHA256SUMS")
        request="${request%% *} $backup_id"
        [[ $phase == stop && "$running_digest $backup_id" == "$request" &&
           $(cat "$site/.upgrade-backup") == "$request" ]] || die '中止请求与运行中的升级包、进度或批次不符'
        if [[ -e $site/.upgrade-abort || -L $site/.upgrade-abort ]]; then
          [[ -f $site/.upgrade-abort && ! -L $site/.upgrade-abort &&
             $(cat "$site/.upgrade-abort") == "$request" ]] || die '已有其他中止请求，请核对批次'
        fi
        write_record "$site/.upgrade-abort" "$request"
        if ! flock -w 30 -x 9; then
          clear_abort_request "$request"
          die '本机仍在执行操作，请查看 .upgrade.log 后重试中止命令'
        fi
        clear_abort_request "$request"
      else
        echo "Local operation in progress: $site" >&2
        if [[ -s $site/.upgrade.log ]]; then tail -n 12 "$site/.upgrade.log"; fi
        exit 75
      fi
    fi
  else
    flock -x 9
  fi

  model=$site/docker-compose.yml
  if [[ ! -f $model ]]; then model=$site/compose.json; fi
  model=$(realpath -e -- "$model")
  release=$(active_release "$prefix") || die "无法定位安装版本，请检查 $prefix/VERSION 与 releases 目录"
  current_version=$(cat "$release/VERSION")
  [[ $current_version =~ ^v[0-9A-Za-z._-]+([+]worker[.][0-9a-f]{7,64})?$ && $release == "$prefix/releases/$current_version" ]] ||
    die "Unexpected active release directory $release"
  if [[ $base == "$prefix" && ! -L $prefix/current ]]; then
    base=$release
    helpers=$base/compose
  fi
  project=$(sed -n 's/^SITE_ID=//p' "$settings")
  [[ $project =~ ^[a-z][a-z0-9-]{0,47}$ ]] || die 'Invalid SITE_ID'
  project=moss-$project
  compose=(docker compose --env-file "$settings" -p "$project" -f "$model")
  if $site_upgrade; then
    local data_root
    data_root=$(sed -n 's/^DATA_ROOT=//p' "$settings")
    [[ $data_root == /* && ! -L $data_root && ! -L $data_root/.moss-site ]] &&
      cmp -s "$site/site.fingerprint" "$data_root/.moss-site" ||
      die "数据卷与站点身份不符，请检查 DATA_ROOT 和原备份"
    (cd "$base" && sha256sum -c --quiet SHA256SUMS)
  fi
  journal=$site/.upgrade-state
  if [[ $action == status ]]; then
    # status never verifies or exports images: it reports the containers on
    # this host and compares them with the recorded installation.
    docker info >/dev/null 2>&1 || die 'Docker daemon is unavailable on this host'
    text=$(container_roles) || die "Cannot read Compose containers for $project"
  elif [[ $action == stop ]]; then
    text=$(installed_roles "$record" "$settings") || die "请检查 $record 和站点角色配置"
  else
    app=$(verified_or_record "$release" app)
    text=$(package_tool -v "$record:/installed.json:ro" -v "$settings:/site.env:ro" roles /installed.json /site.env)
  fi
  while IFS= read -r role; do
    [[ -n $role ]] || continue
    roles+=("$role")
    case $role in pg|communication|control|web|edge) services+=("$role");; *) workers+=("$role");; esac
  done <<< "$text"
  if [[ $action == status ]]; then
    if ! declared=$(installed_roles "$record" "$settings"); then
      die "Cannot read recorded roles from $record; check installed.json and site.env."
    fi
    if [[ ${#roles[@]} -eq 0 ]]; then
      echo "$project $current_version ($prefix): no local containers"
      if [[ -n $declared ]]; then
        echo "Recorded roles have no containers on this host: ${declared//$'\n'/ }" >&2
      fi
      if [[ -f $journal ]]; then
        echo "Upgrade in progress: $journal"
        cat -- "$journal"
        if [[ -s $site/.upgrade.log ]]; then tail -n 12 "$site/.upgrade.log"; fi
      fi
      "${compose[@]}" ps -a 2>/dev/null || true
      exit 1
    fi
  fi
  owned_containers
  if [[ -n $selected_role ]]; then
    if [[ $selected_role == worker ]]; then
      ((${#workers[@]})) || die '本机未安装 Worker，请检查 ROLES'
      services=()
      roles=("${workers[@]}")
    else
      [[ " ${services[*]} " == *" $selected_role "* ]] || die "本机未安装角色 $selected_role，请检查 ROLES"
      workers=()
      services=("$selected_role")
      roles=("$selected_role")
    fi
  fi
  case $action in
    status)
      declared_set=" ${declared//$'\n'/ } "
      missing='' extra=''
      for role in $declared; do
        case " ${roles[*]} " in *" $role "*) ;; *) missing+="$role ";; esac
      done
      for role in "${roles[@]}"; do
        case $declared_set in *" $role "*) ;; *) extra+="$role ";; esac
      done
      echo "$project $current_version ($prefix): ${roles[*]}"
      if [[ -f $journal ]]; then
        echo "Upgrade in progress: $journal"
        cat -- "$journal"
        if [[ -s $site/.upgrade.log ]]; then tail -n 12 "$site/.upgrade.log"; fi
      fi
      if [[ -n $extra ]]; then
        echo "Unrecorded roles have containers on this host: ${extra% }" >&2
      fi
      if [[ -n $missing ]]; then
        echo "Recorded roles have no containers on this host: ${missing% }" >&2
      fi
      # An orphaned service may no longer be a valid Compose service argument.
      "${compose[@]}" ps -a
      if [[ " ${services[*]} " == *' control '* ]]; then
        local running
        id=$(service_id control)
        [[ -n $id ]] || die "Control container disappeared in project $project"
        running=$(docker inspect -f '{{.State.Running}}' "$id") || die "Cannot inspect Control container $id"
        if [[ $running == true ]]; then
          docker exec "$id" mosswork execution nodes
        fi
      fi
      [[ -z $missing && -z $extra ]] || exit 1;;
    stop) stop_local;;
    start)
      [[ ! -e $journal ]] || die "Resume upgrade.sh with the original bundle ($journal). For site migrations use --site"
      restore_local "$release/deploy.sh";;
    upgrade)
      verify_release_images "$release"
      upgrade_local;;
    verify)
      verify_release_images "$release"
      echo "Verified images for $project ($current_version)";;
  esac
}
