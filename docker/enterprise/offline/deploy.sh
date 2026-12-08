#!/usr/bin/env bash
set -euo pipefail
umask 077
die() { echo "$*" >&2; exit 1; }
base=$(cd -- "$(dirname -- "$0")" && pwd -P)
site=${MOSS_SITE_DIR:-/etc/mosswork}
prefix=${MOSS_RELEASE_DIR:-/opt/moss-server}
action=deploy role=control-host node='' generation='' defer=false migrate=false
if [[ ${1:-} != -* && -n ${1:-} ]]; then action=$1; shift; fi
while (($#)); do
  case $1 in
    --role) role=${2:?}; shift 2;; --node) node=${2:?}; shift 2;;
    --incarnation) generation=${2:?}; shift 2;;
    --defer-init) defer=true; shift;; --migrate-only) migrate=true; shift;;
    --prepare-site) action=prepare; shift;; *) die "Unknown argument $1";;
  esac
done
case $action in deploy|init|prepare|check|status|add-worker|recover-worker) ;; *) die "Unknown action $action";; esac
case $role in all-in-one|control-host|pg|communication|control|web|edge|worker) ;; *) die "Unknown role $role";; esac
[[ $EUID == 0 && $(uname -s) == Linux ]] || die 'Run with sudo on Linux amd64'
[[ -z $node || $node =~ ^[a-z][a-z0-9-]{0,47}$ ]] || die 'Invalid node ID'
if [[ $action == recover-worker ]]; then
  role=worker
  [[ -n $node && -n $generation && $defer == false && $migrate == false ]] || die 'Use recover-worker --node ID --incarnation FULL_REGISTERED_GENERATION'
fi
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH COMPOSE_PROFILES COMPOSE_FILE
export DOCKER_HOST=unix:///var/run/docker.sock
docker compose version >/dev/null
install -d -m 0700 "$site"; exec 9>"$site/deploy.lock"; flock -x 9
if [[ ! -e $site/site.env ]]; then install -m 0600 "$base/config/site.env" "$site/site.env"; fi
setting() { sed -n "s/^$1=//p" "$site/site.env"; }
project=$(setting SITE_ID); data=$(setting DATA_ROOT)
[[ $project =~ ^[a-z][a-z0-9-]{0,47}$ && $data =~ ^/([a-zA-Z0-9_-]+/)+[a-zA-Z0-9_-]+$ && $(realpath -m "$data") == "$data" ]] || die 'Invalid SITE_ID or DATA_ROOT'
compose=(docker compose -p "moss-$project" -f "$site/compose.json")
if [[ $action == status ]]; then
  "${compose[@]}" ps -a
  if [[ -n $("${compose[@]}" ps -q control 2>/dev/null) ]]; then "${compose[@]}" exec -T control mosswork execution nodes; fi
  exit
fi
[[ $(docker info -f '{{.OSType}}/{{.Architecture}}') =~ ^linux/(x86_64|amd64)$ ]] || die 'Linux amd64 Docker required'
if [[ $role == worker || $role == all-in-one ]]; then
  [[ -n $node && $(docker info -f '{{.MemoryLimit}} {{.SwapLimit}}') == 'true true' ]] || die 'Worker needs --node, Docker MemoryLimit and SwapLimit'
fi
version=$(cat "$base/VERSION"); [[ $version =~ ^v[0-9A-Za-z._-]+$ ]] || die 'Invalid package version'
release=$prefix/releases/$version
if [[ $base != "$release" ]]; then
  (cd "$base" && sha256sum -c --quiet SHA256SUMS)
  if [[ -e $release ]]; then cmp "$base/SHA256SUMS" "$release/SHA256SUMS" || die 'Version already installed with different content'; else
    install -d "$prefix/releases"; stage=$(mktemp -d "$prefix/releases/.install.XXXXXX")
    cp -a "$base"/{compose,manifest.json,images.tsv,VERSION,deploy.sh,init.sh,SHA256SUMS,README-运维.md,架构说明.md} "$stage"; mkdir "$stage/config"; cp "$base/config/site.env.example" "$stage/config/"; mv "$stage" "$release"
  fi
fi
free_kib() { df -Pk -- "$1" | awk 'END { print $4 }'; }
need_space() {
  local available
  available=$(free_kib "$1")
  [[ $available =~ ^[0-9]+$ ]] && (( available >= $2 )) ||
    die "Insufficient disk space at $1: need $2 KiB, available $available KiB"
}
mkdir -p -m 0700 "$data"
reserve_kib=1048576
need_space "$data" "$reserve_kib"
docker_root=$(docker info -f '{{.DockerRootDir}}')
app='' image_kib=0
declare -a missing=()
while read -r kind ref ident; do
  [[ $kind == app ]] && app=$ref
  case "$kind:$role:$action" in app:*|*:all-in-one:*|*:control-host:*|im:control:*|im:communication:*|pg:pg:*|edge:edge:*) ;; *) continue;; esac
  current=$(docker image inspect -f '{{.Id}}' "$ref" 2>/dev/null || true)
  [[ -z $current || $current == "$ident" ]] || die "Image tag collision $ref"
  if [[ -z $current ]]; then
    archive=$base/images/$kind.tar.gz
    [[ -f $archive ]] || die "Missing $archive; use the original offline bundle"
    bytes=$(gzip -dc -- "$archive" | wc -c)
    image_kib=$((image_kib + (bytes + 1023) / 1024))
    missing+=("$kind $ref $ident")
  fi
done < "$base/images.tsv"
[[ -n $app ]] || die 'Missing application image'
need_space "$docker_root" "$((image_kib + reserve_kib))"
for entry in "${missing[@]}"; do
  read -r kind ref ident <<< "$entry"
  docker load -i "$base/images/$kind.tar.gz"
  [[ $(docker image inspect -f '{{.Id}}' "$ref") == "$ident" ]] || die "Wrong image $ref"
done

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
  docker run --rm -i --pull never --network "$network" --user 0 --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE \
    -e HOST_SITE="$site" -e HOST_DATA="$data" -e PG_SEEN="$pg_seen" -e PYTHONDONTWRITEBYTECODE=1 \
    -v "$site:/site" -v "$data:$data" -v "$release:/bundle:ro" "${extra[@]}" \
    --entrypoint python "$app" /bundle/compose/manage.py "$op" "$role" "$node" "$release" "$gid" "$@"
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
if [[ $action == prepare ]]; then manage issue; exit; fi
trap 'echo "Deployment check failed on $(hostname) for $role $node. Inspect: sudo docker compose -p moss-$project -f $site/compose.json logs --tail 100 ${node:-$role}" >&2' ERR
port_inventory | manage ports
if [[ $action == recover-worker ]]; then
  [[ -s $site/compose.json ]] || die 'Recovery requires the original installed project'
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
  local old
  old=$(service_ids -aq "$node") || return 1
  role_probe "$node" worker-state "moss-$project" "$site/compose.json" "$old"
}
if [[ $action == check ]]; then
  scratch=$(mktemp -d "$site/.check.XXXXXX")
  trap 'rm -rf -- "$scratch"' EXIT
  manage check-model "$scratch"
  probe_compose=(docker compose -p "moss-$project" -f "$scratch/compose.json")
  if [[ -s $site/compose.json ]]; then "${compose[@]}" --profile bootstrap config --quiet; fi
  case $role in web|control-host|all-in-one)
    urls=$(manage worker-urls)
    role_probe web connections web "$urls";;
  esac
  case $role in worker|all-in-one)
    worker_state
    role_probe "$node" connections "$node" '{}';;
  esac
  echo "Checks passed on $(hostname) for $role $node"; exit
fi
if [[ $action == add-worker ]]; then [[ -n $node ]] || die 'Specify --node'; manage add-worker
elif [[ $role == all-in-one || $role == control-host ]]; then manage issue; fi
manage render
"${compose[@]}" --profile bootstrap config --quiet
up() { "${compose[@]}" up --no-deps --no-build -d --wait "$1"; }
if [[ $action == add-worker ]]; then
  origin=$(manage origin); "${compose[@]}" exec -T control mosswork execution add-worker --node "$node" --origin "$origin"
  if [[ -n $("${compose[@]}" ps -q edge 2>/dev/null) ]]; then "${compose[@]}" exec -T edge nginx -t; "${compose[@]}" exec -T edge nginx -s reload; fi
  echo "Registered $node. Transfer $site/enrollment/outbox/$node.tar and verify the site fingerprint."; exit
fi
case $role in all-in-one|control-host|pg) up pg; manage pg-ready;; esac
if $defer; then echo waiting_init; exit; fi
case $role in all-in-one|control-host|control)
  "${compose[@]}" run --rm --no-deps -T im-migrate
  args=(python /initialize.py); if $migrate; then args+=(--migrate-only); fi
  "${compose[@]}" run --rm --no-deps -T initialize "${args[@]}"; if $migrate; then exit; fi;;
esac
case $role in all-in-one|control-host|communication) up communication;; esac
case $role in all-in-one|control-host|control) up control;; esac
case $role in all-in-one|control-host|web) up web;; esac
case $role in all-in-one|control-host|edge) up edge;; esac
if [[ $role == all-in-one || $role == worker ]]; then
  plan=$(worker_state)
  role_probe "$node" connections "$node" '{}'
  case $plan in
    running)
      old=$(service_ids -q "$node")
      expected=$("${compose[@]}" config --hash "$node")
      actual=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.config-hash"}}' "$old")
      [[ $expected == "$node $actual" && $(docker inspect -f '{{.Image}}' "$old") == "$(docker image inspect -f '{{.Id}}' "$app")" ]] ||
        die "recovery_required: active worker configuration changed. Inspect 'mosswork execution nodes', drain the full generation, stop worker and sandboxes, then run recover-worker --node $node --incarnation FULL_GENERATION.";;
    "replace "*)
      manage rotate "${plan#replace }"
      manage render
      up "$node";;
    create) up "$node";;
    *) die "Unexpected Worker deployment state";;
  esac
  [[ $(worker_state) == running ]] || die "Worker $node is not ready in Control"
fi
ln -sfnT "$release" "$prefix/current"
echo "Ready: $role $node ($version)"
