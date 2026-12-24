#!/usr/bin/env bash
set -euo pipefail
umask 077
die() { echo "$*" >&2; exit 1; }
base=$(dirname -- "$(realpath -- "$0")")
install_dir='' role=''
action=deploy node='' generation='' defer=false migrate=false
usage() { source "$base/usage.sh"; offline_help "$action"; }
if [[ ${1:-} != -* && -n ${1:-} ]]; then action=$1; shift; fi
for arg in "$@"; do
  if [[ $arg == --help || $arg == -h ]]; then
    usage; exit
  fi
done
while (($#)); do
  case $1 in
    --install-dir) install_dir=${2:?}; shift 2;;
    --role) role+=${role:+,}${2:?}; shift 2;; --node) node=${2:?}; shift 2;;
    --incarnation) generation=${2:?}; shift 2;;
    --defer-init) defer=true; shift;; --migrate-only) migrate=true; shift;;
    --prepare-site) action=prepare; shift;; -h|--help) usage; exit 0;;
    *) usage >&2; die "Unknown argument $1";;
  esac
done
case $action in deploy|init|prepare|check|status|add-worker|configure-worker|recover-worker|join-code|revoke-join-code|remove-worker|local-start) ;; *) usage >&2; die "Unknown action $action";; esac
[[ $EUID == 0 && $(uname -s) == Linux ]] || die 'Run with sudo on Linux amd64'
[[ -z $node || $node =~ ^[a-z][a-z0-9-]{0,47}$ ]] || die 'Invalid node ID'
if [[ $action == recover-worker ]]; then
  role=worker
  [[ -n $node && -n $generation && $defer == false && $migrate == false ]] || die 'Use recover-worker --node ID --incarnation FULL_REGISTERED_GENERATION'
fi
requested_role=$role
role=${role:-control-host}
[[ $role != *, && $role != ,* && $role != *,,* ]] || die 'Empty role'
IFS=, read -ra requested <<< "$role"
if [[ -z $install_dir && $base == */releases/* && -f $base/VERSION && ${base##*/} == "$(cat "$base/VERSION")" ]]; then
  install_dir=${base%/releases/*}
fi
if [[ -z $install_dir && ( -f $base/installed.json || -f $base/.site-dir ) && ! -L $base/current ]]; then install_dir=$base; fi
prefix=${install_dir:-${MOSS_RELEASE_DIR:-/data/moss-server}}
site=${MOSS_SITE_DIR:-$prefix}
if [[ -z ${MOSS_SITE_DIR:-} && -L $prefix/.site-dir ]]; then
  die '站点目录记录 .site-dir 不能使用软链接。'
elif [[ -z ${MOSS_SITE_DIR:-} && -f $prefix/.site-dir ]]; then
  site=$(cat "$prefix/.site-dir")
elif [[ -z ${MOSS_SITE_DIR:-} && -L $prefix/deploy.lock ]]; then
  site=$(dirname -- "$(realpath -e -- "$prefix/deploy.lock")")
elif [[ -z ${MOSS_SITE_DIR:-} && ( -f /etc/mosswork/site.env || -f /etc/mosswork/.runtime/.env ) &&
        ( $prefix == /opt/moss-server || ( -z $install_dir && ! -e $prefix/.runtime/.env &&
          ! -e $prefix/.env && ! -e $prefix/site.env ) ) ]]; then
  site=/etc/mosswork
  prefix=${install_dir:-${MOSS_RELEASE_DIR:-/opt/moss-server}}
elif [[ -n ${MOSS_SITE_DIR:-} && -z $install_dir && -z ${MOSS_RELEASE_DIR:-} ]]; then
  prefix=/opt/moss-server
fi
valid_path() { [[ $1 =~ ^/([a-zA-Z0-9_+.-]+/)*[a-zA-Z0-9_+.-]+$ && $(realpath -m -- "$1") == "$1" ]]; }
valid_path "$prefix" && valid_path "$site" || die '请使用独立的绝对安装目录，路径不能含空格、软链接或相对路径段。'
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH COMPOSE_PROFILES COMPOSE_FILE
export DOCKER_HOST=unix:///var/run/docker.sock
docker compose version >/dev/null
for directory in "$site" "$prefix"; do
  [[ -d $directory ]] || install -d -m 0700 "$directory"
done
if [[ ${MOSS_DEPLOY_LOCK_HELD:-} == 1 ]]; then
  [[ /proc/self/fd/9 -ef $site/deploy.lock ]] || die 'Incorrect inherited deploy.lock'
else
  exec 9>>"$site/deploy.lock"
fi
flock -x 9

stage_release() {
  version=$(cat "$base/VERSION"); [[ $version =~ ^v[0-9A-Za-z._-]+([+]worker[.][0-9a-f]{7,64})?$ ]] || die 'Invalid package version'
  release=$prefix/releases/$version
  if [[ $base != "$release" ]]; then
    local hash
    hash=$(sha256sum "$base/SHA256SUMS")
    if [[ ${MOSS_DEPLOY_LOCK_HELD:-} != 1 || ${MOSS_UPGRADE_OUTER_COMMIT:-} != 1 ||
          ${MOSS_VERIFIED_BUNDLE:-} != "${hash%% *}" ]]; then
      (cd "$base" && sha256sum -c --quiet SHA256SUMS)
    fi
    if [[ -e $release ]]; then cmp "$base/SHA256SUMS" "$release/SHA256SUMS" || die 'Version already installed with different content'; else
      install -d "$prefix/releases"; stage=$(mktemp -d "$prefix/releases/.install.XXXXXX")
      cp -a "$base"/{compose,manifest.json,images.tsv,VERSION,clients.sha256,SHA256SUMS,README-运维.md,架构说明.md} "$base/"*.sh "$stage/"
      if [[ -f $base/旧版签发运维.md ]]; then cp "$base/旧版签发运维.md" "$stage/"; fi
      # Private extraction directories may mask read bits on standalone container mounts.
      chmod 755 "$stage/compose"
      chmod 644 "$stage/compose/"*.py
      if [[ -f $stage/compose/im-migrations.json ]]; then chmod 644 "$stage/compose/im-migrations.json"; fi
      chmod 755 "$stage/compose/init-databases.sh"
      if [[ -d $base/plugin-catalog ]]; then cp -a "$base/plugin-catalog" "$stage/"; fi
      if [[ -d $base/scripts ]]; then cp -a "$base/scripts" "$stage/"; fi
      mkdir "$stage/config"; cp "$base/config/"{site.env.example,customer-pg.json.example} "$stage/config/"
      if [[ -f $base/config/site.env.template ]]; then cp "$base/config/site.env.template" "$stage/config/"; fi
      mv -T "$stage" "$release"
    fi
  fi
}

free_kib() { df -Pk -- "$1" | awk 'END { print $4 }'; }
need_space() {
  local available
  available=$(free_kib "$1")
  [[ $available =~ ^[0-9]+$ ]] && (( available >= $2 )) ||
    die "Insufficient disk space at $1: need $2 KiB, available $available KiB"
}
prepare_images() {
  mkdir -p -m 0700 "$data"
  reserve_kib=1048576
  need_space "$data" "$reserve_kib"
  docker_root=$(docker info -f '{{.DockerRootDir}}')
  local archives=$base
  if [[ $base == "$release" && ! -d $base/images && -d $prefix/images ]] &&
     cmp -s "$base/images.tsv" "$prefix/images.tsv"; then archives=$prefix; fi
  image_kib=0
  declare -a missing=()
  while read -r kind _; do
    if [[ ${1:-} == management && $kind != app ]]; then continue; fi
    case $kind in
      app) ;;
      im) selected control || selected communication || continue;;
      pg|edge) selected "$kind" || continue;;
      *) continue;;
    esac
    # Exit 0 with an ID: verified. Exit 0 with no output: the tag is truly
    # missing (--optional). Non-zero: the tag may exist but has no receipt yet
    # or inspect failed, so verify once via the slow path instead of reloading.
    if current=$(verified_image "$base" "$kind" --optional --fast 2>/dev/null); then
      [[ -n $current ]] && continue
    else
      current=$(verified_image "$base" "$kind" --optional) || die "Cannot verify $kind image"
      [[ -n $current ]] && continue
    fi
    archive=$archives/images/$kind.tar.gz
    [[ -f $archive ]] || die "Missing $archive; use the original offline bundle"
    bytes=$(bundle_image_bytes "$archives" "$kind")
    image_kib=$((image_kib + (bytes + 1023) / 1024))
    missing+=("$kind")
  done < "$base/images.tsv"
  need_space "$docker_root" "$((image_kib + reserve_kib))"
  for kind in "${missing[@]}"; do
    docker load -i "$archives/images/$kind.tar.gz"
    # The loaded archive is the image itself: verify its config digest and
    # record the receipt without a second full `docker image save`.
    gzip -dc -- "$archives/images/$kind.tar.gz" |
      "$base/compose/image-check" --cache "$site/.image-checks" --verify-archive - "$base/images.tsv" "$kind" >/dev/null
  done
  app=$(verified_or_record "$base" app)
}

source "$base/lifecycle.sh"
if [[ -f $base/local_start.sh ]]; then
  source "$base/local_start.sh"
  envfile=$(runtime_env_file "$site")
else
  # Legacy upgrade drivers can restore an existing installation without the
  # local-start helper. Never bootstrap a new site through this fallback.
  [[ -e $site/.upgrade-state && ${MOSS_DEPLOY_LOCK_HELD:-} == 1 &&
     ! -e $site/.runtime && ! -L $site/.runtime && ! -L $site/.env && -f $site/.env ]] ||
    die '缺少 local_start.sh，请检查离线包。'
  envfile=$site/.env
fi
if [[ ! -e $site/.upgrade-state || ${MOSS_DEPLOY_LOCK_HELD:-} != 1 ]]; then
  require_installed_version
  if [[ $base == "$prefix" && ! -L $prefix/current && -s $site/installed.json ]]; then
    base=$(active_release "$prefix") || die '找不到已安装版本，请恢复原版本目录。'
  fi
fi
if [[ $action == join-code || $action == revoke-join-code || $action == remove-worker || $action == local-start ]]; then
  source "$base/local_start.sh"
  if [[ $action == local-start ]]; then start_from_config; else manage_enrollment; fi
  exit
fi
if [[ ! -e $envfile ]]; then
  source_env=$base/config/site.env
  [[ ! -L $base/config && ! -L $source_env && -f $source_env ]] ||
    die '请检查 config/site.env，旧版签发流程请按 config/site.env.example 配置。'
  install -d -m 0700 "$site/.runtime"
  envfile=$site/.runtime/.env
  install -m 0600 "$source_env" "$envfile"
fi
setting() { sed -n "s/^$1=//p" "$envfile"; }
if [[ $action == add-worker || $action == configure-worker ]] &&
   [[ -e $site/.dynamic-workers || $(setting DYNAMIC_WORKERS) == 1 ]]; then
  die '动态站点请使用 sudo ./deploy.sh join-code 加入，调整资源前先在执行机停止 Worker。'
fi
project=$(setting SITE_ID); data=$(setting DATA_ROOT)
pg_mode=$(setting PG_MODE)
pg_mode=${pg_mode#\'}; pg_mode=${pg_mode%\'}
case ${pg_mode:-issued} in
  issued) bundled_pg=pg,;;
  customer) bundled_pg='';;
  *) die 'PG_MODE must be issued or customer';;
esac
roles=, issue_site=false
for entry in "${requested[@]}"; do
  case $entry in
    all-in-one) roles+="${bundled_pg}communication,control,web,edge,worker,"; issue_site=true;;
    control-host) roles+="${bundled_pg}communication,control,web,edge,"; issue_site=true;;
    pg)
      [[ $pg_mode != customer ]] || die 'PG_MODE=customer uses customer-owned databases; remove --role pg'
      roles+='pg,';;
    app) roles+='communication,control,web,edge,';;
    communication|control|web|edge|worker) roles+="$entry,";;
    *) die "Unknown role $entry";;
  esac
done
selected() { [[ $roles == *",$1,"* ]]; }
if [[ -z $data || ( $data == /data/moss-server/data && $prefix != /data/moss-server &&
      ! -e $site/site.env && ! -e $site/installed.json && ! -e $site/pending-render.json ) ]]; then
  data=$prefix/data
  # Materialize the per-host default so lifecycle tools and Compose see the same path.
  resolved_env=$(realpath -e -- "$envfile")
  tmp_env=$(mktemp "$resolved_env.XXXXXX")
  awk -v root="$data" '/^DATA_ROOT=/{print "DATA_ROOT="root; found=1; next} {print} END{if(!found) print "DATA_ROOT="root}' "$resolved_env" > "$tmp_env"
  mv -fT -- "$tmp_env" "$resolved_env"
fi
[[ $project =~ ^[a-z][a-z0-9-]{0,47}$ ]] && valid_path "$data" && [[ $data != "$prefix" && $data != "$site" ]] || die 'Invalid SITE_ID or DATA_ROOT'
model=$site/docker-compose.yml
# Old containers and recovery commands may still refer to the original JSON path.
if [[ ! -e $model && -e $site/compose.json ]]; then model=$site/compose.json; fi
compose=(docker compose --env-file "$envfile" -p "moss-$project" -f "$model")
if [[ $action == status ]]; then
  if [[ -f $site/.upgrade-state ]]; then cat -- "$site/.upgrade-state"; fi
  "${compose[@]}" ps -a
  if [[ -n $("${compose[@]}" ps -q control 2>/dev/null) ]]; then "${compose[@]}" exec -T control mosswork execution nodes; fi
  exit
fi
[[ $(docker info -f '{{.OSType}}/{{.Architecture}}') =~ ^linux/(x86_64|amd64)$ ]] || die 'Linux amd64 Docker required'
if selected worker; then
  [[ -n $node && $(docker info -f '{{.MemoryLimit}} {{.SwapLimit}}') == 'true true' ]] || die 'Worker needs --node, Docker MemoryLimit and SwapLimit'
fi
stage_release
case $action in deploy|init|prepare|recover-worker) verify_script_link "$prefix" check;; esac
activate() { activate_release "$prefix" "$site" "$release"; }
journal=$site/.upgrade-state
upgrading=false
if [[ -e $journal ]]; then
  [[ ${MOSS_DEPLOY_LOCK_HELD:-} == 1 ]] || die "Resume upgrade.sh with the original bundle ($journal)"
  read -r phase saved_hash expected_roles < "$journal"
  digest=$(sha256sum "$base/SHA256SUMS")
  [[ $phase == restore && ${digest%% *} == "$saved_hash" && -n $expected_roles ]] || die "Wrong upgrade phase or bundle"
  upgrading=true
fi
if [[ -L $prefix/current && ! -e $prefix/current/site_upgrade.sh &&
      $(realpath -- "$prefix/current") != "$release" && $action == deploy &&
      -z ${MOSS_SITE_UPGRADE_BACKUP_ID:-} ]] && { selected worker || selected control || selected web; }; then
  echo "This release requires resource migration. Keep writes stopped and use the extracted new bundle:" >&2
  echo "sudo bash ./upgrade.sh --site --install-dir $prefix" >&2
  if $upgrading; then echo "Local services already stopped. Progress retained in $journal" >&2; fi
  exit 75
fi
upgrade_step() {
  $upgrading || return 0
  local temp
  temp=$(mktemp "$journal.XXXXXX")
  awk '$1 != "active" && $1 != "target" && $1 != "source"' "$journal" > "$temp"
  printf 'source %s\ntarget %s\nactive %s\n' "$(basename "$(active_release "$prefix")")" "$version" "$1" >> "$temp"
  if [[ ${2:-} == done ]] && ! grep -qxF "ready $1" "$temp"; then printf 'ready %s\n' "$1" >> "$temp"; fi
  mv -fT "$temp" "$journal"
}
# The port, image and storage preflights can fail before any container starts.
upgrade_step "${node:-preflight-$role}"
prepare_images

service_ids() {
  docker ps "$1" --no-trunc --filter "label=com.docker.compose.project=moss-$project" \
    --filter "label=com.docker.compose.service=$2" --filter 'label=com.docker.compose.oneoff=False'
}
gid=$(stat -c %g /var/run/docker.sock)
pg_seen=$(service_ids -aq pg)
if [[ ! -f $site/installed.json && ! -f $site/pending-render.json ]]; then
  existing=$(docker ps -aq --filter "label=com.docker.compose.project=moss-$project" --filter 'label=com.docker.compose.oneoff=False')
  [[ -z $existing ]] || die "Existing project containers with no installation record; restore original site directory and volumes"
fi
scratch=''
manage() {
  local op=$1 network=none
  shift
  local -a extra=()
  if [[ $op == ports ]]; then network=host; extra+=(--cap-add NET_BIND_SERVICE); fi
  if [[ -n $scratch ]]; then extra+=(-v "$scratch:$scratch"); fi
  if [[ $op == clients && -d $base/desktop-clients ]]; then extra+=(-v "$base/desktop-clients:/client-source:ro")
  elif [[ $op == clients && -d $prefix/desktop-clients ]]; then extra+=(-v "$prefix/desktop-clients:/client-source:ro"); fi
  docker run --rm -i --pull never --network "$network" --user 0 --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE \
    -e HOST_SITE="$site" -e HOST_DATA="$data" -e PG_SEEN="$pg_seen" -e PYTHONDONTWRITEBYTECODE=1 \
    -v "$site:/site" -v "$data:$data" -v "$release:/bundle:ro" "${extra[@]}" \
    --entrypoint python "$app" /bundle/compose/manage.py "$op" "${roles:1:-1}" "$node" "$release" "$gid" "$@"
}
port_inventory() {
  local ids cid pid link pids
  ids=$(docker ps -q --no-trunc)
  for cid in $ids; do
    docker inspect -f '{{printf "%s\t%s\t%s\t%s\t%s\t" .Id (index .Config.Labels "com.docker.compose.project") (index .Config.Labels "com.docker.compose.service") (index .Config.Labels "com.docker.compose.oneoff") .HostConfig.NetworkMode}}{{json .NetworkSettings.Ports}}' "$cid"
  done
  for service in edge "$node"; do
    [[ -n $service ]] || continue
    cid=$(service_ids -q "$service")
    [[ -n $cid ]] || continue
    pids=$(docker top "$cid" -eo pid)
    for pid in $pids; do
      [[ $pid =~ ^[0-9]+$ ]] || continue
      while IFS= read -r link; do
        if [[ $link =~ ^socket:\[([0-9]+)\]$ ]]; then printf 'socket\t%s\t%s\n' "$cid" "${BASH_REMATCH[1]}"; fi
      done < <(readlink /proc/"$pid"/fd/* 2>/dev/null || true)
    done
  done
}
local_config=$(setting LOCAL_CONFIG)
if [[ $action == deploy && $upgrading == false && $local_config != 1 && -e $site/.dynamic-workers ]]; then
  apply_issued_config
  compose=(docker compose --env-file "$envfile" -p "moss-$project" -f "$model")
fi
if [[ $action == prepare ]]; then manage prepare; active_release "$prefix" >/dev/null || activate; exit; fi
trap 'echo "Deployment check failed on $(hostname) for $role $node. Inspect: sudo docker compose -p moss-$project -f $model logs --tail 100 ${node:-$role}" >&2' ERR
port_inventory | manage ports
if [[ $action == recover-worker ]]; then
  [[ -s $model ]] || die 'Recovery requires the original installed project'
  manage validate
  "${compose[@]}" run --rm --no-deps -T "$node" mosswork execution confirm-stop --node "$node" --incarnation "$generation"
fi
probe_compose=("${compose[@]}")
role_probe() {
  local service=$1 live
  shift
  live=$(service_ids -q "$service")
  if [[ -n $live && $1 == connections ]]; then
    docker exec -i "$live" python - "$@" < "$release/compose/checks.py"
  else
    "${probe_compose[@]}" run --rm --no-deps -T --entrypoint python "$service" - "$@" < "$release/compose/checks.py"
  fi
}
worker_state() {
  local old phase=''
  old=$(service_ids -aq "$node") || return 1
  if [[ $local_config == 1 && -s $site/pending-render.json && ! -e $site/.installed ]]; then
    phase=first
  fi
  role_probe "$node" worker-state "moss-$project" "$model" "$old" "$phase"
}
pg_preflight() {
  local -a args=(python /check_customer_pg.py "$1")
  if [[ -e $site/customer-pg.bound ]]; then args+=(--bound); fi
  "${probe_compose[@]}" --profile bootstrap run --rm --no-deps -T pg-preflight "${args[@]}"
}
if [[ $action == check ]]; then
  scratch=$(mktemp -d "$site/.check.XXXXXX")
  trap 'rm -rf -- "$scratch"' EXIT
  manage check-model "$scratch"
  probe_compose=(docker compose --env-file "$envfile" -p "moss-$project" -f "$scratch/docker-compose.yml")
  if [[ -s $model ]]; then "${compose[@]}" --profile bootstrap config --quiet; fi
  if selected control; then pg_preflight --check; fi
  if selected web; then
    urls=$(manage worker-urls)
    role_probe web connections web "$urls"
  fi
  if selected worker; then
    worker_state
    role_probe "$node" connections "$node" '{}'
  fi
  echo "Checks passed on $(hostname) for $role $node"; exit
fi
if [[ $action == add-worker || $action == configure-worker ]]; then
  [[ -n $node && -s $model && $role == control ]] || die "Use $action --role control --node ID on the installed issuer"
  if [[ $action == configure-worker ]]; then
    "${compose[@]}" --profile bootstrap run --rm --no-deps -T initialize python /initialize.py --check-worker-stopped "$node"
  fi
  manage "$action"
elif $issue_site && [[ $local_config != 1 ]]; then manage issue; fi
manage render
model=$site/docker-compose.yml
compose=(docker compose --env-file "$envfile" -p "moss-$project" -f "$model")
"${compose[@]}" --profile bootstrap config --quiet
if selected web; then manage clients; fi
up() {
  # Older Compose releases can wait for unrelated services of this project.
  local target=$1 cid state deadline=$((SECONDS + 240))
  "${compose[@]}" up --no-deps --no-build -d "$target"
  cid=$(service_ids -aq "$target")
  [[ -n $cid ]] || die "Missing $target container after compose up"
  # Workers need nginx's private Control route while the public Web is stopped.
  if [[ $target == edge && ${MOSS_SITE_INTERNAL_EDGE:-} == 1 ]] && $upgrading; then
    docker exec "$cid" nginx -t
    return
  fi
  while ((SECONDS < deadline)); do
    state=$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$cid")
    case $state in
      'running healthy') return;;
      'running starting'|'created none'|'created starting') sleep 2;;
      *) die "$target failed readiness: $state";;
    esac
  done
  die "$target did not become ready within 240 seconds"
}
if [[ $action == add-worker || $action == configure-worker ]]; then
  "${compose[@]}" --profile bootstrap run --rm --no-deps -T initialize python /initialize.py "--$action" "$node"
  if [[ $action == add-worker && -n $("${compose[@]}" ps -q edge 2>/dev/null) ]]; then "${compose[@]}" exec -T edge nginx -t; "${compose[@]}" exec -T edge nginx -s reload; fi
  echo "Registered $node. Transfer $site/enrollment/outbox/$node.tar and verify the site fingerprint."; exit
fi
if selected pg; then upgrade_step pg; up pg; manage pg-ready; upgrade_step pg done; fi
if selected control; then upgrade_step migrations; fi
if [[ $pg_mode == customer || $local_config == 1 ]] && selected control; then
  probe_compose=("${compose[@]}")
  pg_preflight --bind
  touch "$site/customer-pg.bound"
elif selected control && ! $defer; then
  probe_compose=("${compose[@]}")
  pg_preflight --check
fi
if $defer; then
  if [[ $local_config == 1 ]]; then manage complete; fi
  active_release "$prefix" >/dev/null || activate
  echo waiting_init; exit
fi
check_resources() {
  local mode=check release_hash
  local -a extra=()
  release_hash=$(sha256sum "$release/SHA256SUMS")
  if [[ ${MOSS_SITE_MIGRATED:-} == 1 ]]; then
    mode=ready
    extra=(--source "$(basename "$(active_release "$prefix")")" --backup-id "$MOSS_SITE_UPGRADE_BACKUP_ID")
  fi
  if ! "${compose[@]}" --profile bootstrap run --rm --no-deps -T \
    -v "$release/compose:/migration:ro" --entrypoint python "$1" \
    /migration/site_migration.py "$mode" --site "$project" --bundle "${release_hash%% *}" "${extra[@]}"; then
    echo "Resources not verified. Keep traffic closed. Run the new bundle's upgrade.sh --site --install-dir $prefix" >&2
    exit 75
  fi
}
if selected control && [[ $local_config == 1 && -f $site/.initialized-$version && $upgrading == false ]]; then
  echo '数据库已初始化，复用现有站点。'
elif selected control; then
  "${compose[@]}" --profile bootstrap run --rm --no-deps -T initialize python /initialize.py --check-site
  if $migrate && $upgrading && [[ -n ${MOSS_SITE_UPGRADE_BACKUP_ID:-} ]]; then
    "${compose[@]}" --profile bootstrap run --rm --no-deps -T \
      -v "$release/compose:/migration:ro" --entrypoint python initialize \
      /migration/site_migration.py prepare --site "$project" --bundle "$saved_hash" \
      --source "$(basename "$(active_release "$prefix")")" --backup-id "$MOSS_SITE_UPGRADE_BACKUP_ID"
  fi
  "${compose[@]}" --profile bootstrap run --rm --no-deps -T im-migrate
  args=(python /initialize.py); if $migrate; then args+=(--migrate-only); fi
  "${compose[@]}" --profile bootstrap run --rm --no-deps -T initialize "${args[@]}"
  if $migrate; then active_release "$prefix" >/dev/null || activate; exit; fi
  check_resources initialize
  if [[ $local_config == 1 ]]; then touch "$site/.initialized-$version"; fi
elif selected worker; then
  check_resources "migration_$node"
elif selected web; then
  check_resources web
fi
if [[ $local_config == 1 && ,$(setting ROLES), != *,control,* ]] && selected communication; then
  echo '等待 Control 完成通信库迁移。'
  "${compose[@]}" --profile bootstrap run --rm --no-deps -T im-ready
fi
for target in communication control web edge; do
  if selected "$target"; then upgrade_step "$target"; up "$target"; upgrade_step "$target" done; fi
done
if selected worker; then
  upgrade_step "$node"
  plan=$(worker_state)
  if [[ ${MOSS_SITE_MIGRATED:-} == 1 ]]; then
    deadline=$((SECONDS + 600))
    until role_probe "$node" connections "$node" '{}'; do
      ((SECONDS < deadline)) || die 'Control route not ready. Resume upgrade.sh --site'
      sleep 5
    done
  else
    role_probe "$node" connections "$node" '{}'
  fi
  case $plan in
    running)
      old=$(service_ids -q "$node")
      expected=$("${compose[@]}" config --hash "$node")
      actual=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.config-hash"}}' "$old")
      running=$(docker inspect -f '{{.Image}}' "$old")
      [[ $expected == "$node $actual" && $running =~ ^sha256:[0-9a-f]{64}$ ]] &&
        verified_image "$base" app --fast --running "$running" >/dev/null ||
        die "recovery_required: active worker configuration changed. Inspect 'mosswork execution nodes', drain the full generation, stop worker and sandboxes, then run recover-worker --node $node --incarnation FULL_GENERATION.";;
    "replace "*)
      manage rotate "${plan#replace }"
      manage render
      up "$node";;
    create) up "$node";;
    *) die "Unexpected Worker deployment state";;
  esac
  [[ $(worker_state) == running ]] || die "Worker $node is not ready in Control"
  upgrade_step "$node" done
fi
if [[ $local_config == 1 ]]; then manage complete; fi
if $upgrading; then
  # Older upgrade drivers invoke this new installer once per batch and link
  # only the six original scripts when they activate. Link verify.sh here so
  # the recovery entry exists at the install root after such an upgrade.
  if [[ ${MOSS_UPGRADE_OUTER_COMMIT:-} == 1 && -z ${MOSS_SITE_UPGRADE_BACKUP_ID:-} ]]; then
    [[ -x $release/verify.sh ]] || die 'Missing management script verify.sh'
    verify_script_link "$prefix" install
  fi
  # The last batch may activate only after every recorded local role passed
  # its probe.
  if [[ ${MOSS_UPGRADE_OUTER_COMMIT:-} == 1 ]]; then exit 0; fi
  for target in $expected_roles; do
    grep -qxF "ready $target" "$journal" || exit 0
  done
  last_role=${expected_roles##* }
  if [[ -n $node ]]; then [[ $node == "$last_role" ]] || exit 0; else selected "$last_role" || exit 0; fi
fi
activate
echo "Ready: $role $node ($version)"
