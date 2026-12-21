#!/usr/bin/env bash
# Shared by start.sh, stop.sh, status.sh and upgrade.sh.
die() { echo "$*" >&2; exit 1; }

activate_release() {
  local prefix=$1 site=$2 release=$3 item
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
  local extra=''
  case $action in
    stop) extra=' [--drain-timeout SECONDS]';;
    upgrade) extra=' --bundle EXTRACTED_DIR_OR_TAR_GZ [--drain-timeout SECONDS]';;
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

stop_local() {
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
  # Leave the DB, control route and ingress available until all local workers have proof.
  for role in edge web control communication pg; do
    [[ " ${roles[*]} " == *" $role "* ]] || continue
    id=$(service_id "$role")
    if [[ -n $id && $(docker inspect -f '{{.State.Status}}' "$id") != exited ]]; then
      docker stop "$id"
    fi
  done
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
  local source name sidehash digest version phase=stop record target kind ref ident actual
  source=$(realpath -e -- "$bundle")
  if [[ -f $source ]]; then
    if [[ -f $source.sha256 ]]; then
      read -r sidehash name < "$source.sha256"
      [[ $sidehash =~ ^[a-f0-9]{64}$ && ${name#\*} == "$(basename -- "$source")" ]] || die 'Invalid archive SHA-256 sidecar'
      printf '%s  %s\n' "$sidehash" "$source" | sha256sum -c --quiet -
    fi
    scratch=$(mktemp -d "$prefix/.upgrade.XXXXXX")
    trap 'rm -rf -- "$scratch"' EXIT
    name=$(package_tool -v "$source:/archive:ro" -v "$scratch:/stage" unpack /archive /stage)
    source=$scratch/$name
  fi
  [[ -d $source ]] || die 'Provide an extracted offline release directory or release tar.gz'
  version=$(package_tool -v "$source:/bundle:ro" verify /bundle "$current_version")
  target="$prefix/releases/$version"
  if [[ -d $target ]]; then
    cmp -s "$source/SHA256SUMS" "$target/SHA256SUMS" || die "Different content already installed for $version"
  fi
  # A tag collision would make the deployment fail even with a valid offline archive.
  while read -r kind ref ident; do
    actual=$(docker image ls -q --no-trunc "$ref")
    [[ -z $actual || $actual == "$ident" ]] || die "Image tag collision: $ref"
  done < "$source/images.tsv"
  digest=$(sha256sum "$source/SHA256SUMS"); digest=${digest%% *}
  record="$digest ${roles[*]}"
  if [[ -f $journal ]]; then
    read -r phase saved < "$journal"
    [[ $saved == "$record" && ( $phase == stop || $phase == restore ) ]] ||
      die "Resume the original release and local roles recorded in $journal"
  elif [[ $version == "$current_version" ]]; then
    # A completed release can be retried without draining a ready worker again.
    phase=restore
  fi
  if [[ ! -f $journal ]]; then write_record "$journal" "$phase $record"; fi
  if [[ $phase == stop ]]; then
    stop_local
    write_record "$journal" "restore $record"
  fi
  export MOSS_UPGRADE_OUTER_COMMIT=1
  restore_local "$source/deploy.sh"
  activate_release "$prefix" "$site" "$target"
  [[ $(realpath -- "$prefix/current") == "$target" ]] || die "Installer did not activate $version"
  rm -- "$journal"
  echo "Ready: $project ($version)"
}

lifecycle_main() {
  local action=$1 invoked base helpers prefix site model settings record release project current_version app
  local bundle='' timeout=300 journal text role id explicit=''
  local -a compose roles=() workers=() services=()
  shift
  umask 077
  invoked=$(cd -- "$(dirname -- "$0")" && pwd -P)
  base=$(dirname -- "$(realpath -- "$0")")
  helpers=$base/compose
  while (($#)); do
    case $1 in
      --install-dir) explicit=${2:?Missing install directory}; shift 2;;
      --bundle) [[ $action == upgrade ]] || die 'Unexpected --bundle'; bundle=${2:?Missing bundle}; shift 2;;
      --drain-timeout) [[ $action == stop || $action == upgrade ]] || die 'Unexpected --drain-timeout'
        timeout=${2:?Missing timeout}; shift 2;;
      -h|--help) usage; return;;
      *) die "Unknown argument $1";;
    esac
  done
  [[ $action != upgrade || -n $bundle ]] || { usage >&2; exit 2; }
  [[ $timeout =~ ^[0-9]+$ ]] || die 'Use a non-negative drain timeout in seconds'
  [[ $EUID == 0 && $(uname -s) == Linux ]] || die 'Run with sudo on the Linux Docker host'
  prefix=${explicit:-/data/moss-server}
  if [[ -z $explicit && -L $invoked/current && -f $invoked/installed.json ]]; then prefix=$invoked; fi
  prefix=$(realpath -e -- "$prefix")
  site=$prefix
  if [[ -f $prefix/installed.json ]]; then
    site=$(dirname -- "$(realpath -e -- "$prefix/installed.json")")
  elif [[ $prefix == "${MOSS_RELEASE_DIR:-/opt/moss-server}" ]]; then
    site=$(realpath -e -- "${MOSS_SITE_DIR:-/etc/mosswork}")
  fi
  record=$site/installed.json
  [[ -f $record && -L $prefix/current ]] || die "No offline installation record under $prefix"
  unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_PROFILES COMPOSE_ENV_FILES
  export DOCKER_HOST=unix:///var/run/docker.sock COMPOSE_IGNORE_ORPHANS=true
  exec 9>>"$site/deploy.lock"
  if [[ $action == status ]]; then flock -s 9; else flock -x 9; fi

  settings=$prefix/.env
  model=$prefix/docker-compose.yml
  if [[ ! -f $settings ]]; then settings=$site/site.env; fi
  if [[ ! -f $model ]]; then model=$site/compose.json; fi
  model=$(realpath -e -- "$model")
  release=$(realpath -e -- "$prefix/current")
  current_version=$(cat "$release/VERSION")
  [[ $current_version =~ ^v[0-9A-Za-z._-]+([+]worker[.][0-9a-f]{7,64})?$ && $release == "$prefix/releases/$current_version" ]] ||
    die "Unexpected active release directory $release"
  project=$(sed -n 's/^SITE_ID=//p' "$settings")
  [[ $project =~ ^[a-z][a-z0-9-]{0,47}$ ]] || die 'Invalid SITE_ID'
  project=moss-$project
  compose=(docker compose --env-file "$settings" -p "$project" -f "$model")
  app=$(awk '$1 == "app" {print $3}' "$release/images.tsv")
  [[ $app =~ ^sha256:[0-9a-f]{64}$ ]] || die 'Missing installed application image ID'
  text=$(package_tool -v "$record:/installed.json:ro" -v "$settings:/site.env:ro" roles /installed.json /site.env)
  while IFS= read -r role; do
    roles+=("$role")
    case $role in pg|communication|control|web|edge) services+=("$role");; *) workers+=("$role");; esac
  done <<< "$text"
  owned_containers
  journal=$site/.upgrade-state
  case $action in
    status)
      echo "$project $current_version ($prefix): ${roles[*]}"
      if [[ -f $journal ]]; then
        echo "Upgrade in progress: $journal"
        cat -- "$journal"
      fi
      "${compose[@]}" ps -a "${roles[@]}"
      if [[ " ${services[*]} " == *' control '* ]]; then
        id=$(service_id control)
        if [[ -n $id && $(docker inspect -f '{{.State.Running}}' "$id") == true ]]; then
          docker exec "$id" mosswork execution nodes
        fi
      fi;;
    stop) stop_local;;
    start)
      [[ ! -e $journal ]] || die "Resume upgrade.sh --bundle with the original bundle ($journal)"
      restore_local "$release/deploy.sh";;
    upgrade) upgrade_local;;
  esac
}
