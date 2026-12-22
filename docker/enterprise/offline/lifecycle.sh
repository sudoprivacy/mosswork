#!/usr/bin/env bash
# Shared by start.sh, stop.sh, status.sh, upgrade.sh and verify.sh.
die() { echo "$*" >&2; exit 1; }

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

# Older installations may already have a local script under this new name.
verify_script_link() {
  local entry=$1/verify.sh
  if [[ -L $entry && $(readlink "$entry") == current/verify.sh ]]; then return 0; fi
  [[ ! -e $entry && ! -L $entry ]] || die "Refusing to replace $entry. Move it aside and retry."
  if [[ $2 == install ]]; then ln -sT current/verify.sh "$entry"; fi
}

activate_release() {
  local prefix=$1 site=$2 release=$3 item
  [[ -x $release/verify.sh ]] || die 'Missing management script verify.sh'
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
  local extra=''
  case $action in
    stop) extra=' [--drain-timeout SECONDS]';;
    upgrade) extra=' (--bundle EXTRACTED_DIR_OR_TAR_GZ | --site [--preflight | --backup-id ID]) [--drain-timeout SECONDS]';;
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
  local source name sidehash digest version phase=stop record target
  verify_script_link "$prefix" check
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
  check_bundle_images "$source"
  digest=$(sha256sum "$source/SHA256SUMS"); digest=${digest%% *}
  record="$digest ${roles[*]}"
  if [[ -f $journal ]]; then
    read -r phase saved < "$journal"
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
  if $site_upgrade; then
    source "$base/site_upgrade.sh"
    source "$base/upgrade_files.sh"
    run_site_upgrade
    return
  fi
  if [[ ! -f $journal ]]; then write_record "$journal" "$phase $record"; fi
  if [[ $phase == stop ]]; then
    stop_local
    write_record "$journal" "restore $record"
  fi
  export MOSS_UPGRADE_OUTER_COMMIT=1
  restore_local "$source/deploy.sh"
  finish_upgrade
}

finish_upgrade() {
  # The symlink change and removal of the journal are separate filesystem operations.
  if $site_upgrade; then write_record "$journal" "activate $record"; fi
  activate_release "$prefix" "$site" "$target"
  [[ $(realpath -- "$prefix/current") == "$target" ]] || die "Installer did not activate $version"
  rm -- "$journal"
  echo "Ready: $project ($version)"
}

lifecycle_main() {
  local action=$1 invoked base helpers prefix site model settings record release project current_version app
  local bundle='' timeout=300 journal text role id explicit='' declared='' missing='' extra='' declared_set=''
  local site_upgrade=false preflight=false backup_id=''
  local -a compose roles=() workers=() services=()
  shift
  umask 077
  unset MOSS_SITE_UPGRADE_BACKUP_ID MOSS_SITE_MIGRATED MOSS_SITE_INTERNAL_EDGE
  invoked=$(cd -- "$(dirname -- "$0")" && pwd -P)
  base=$(dirname -- "$(realpath -- "$0")")
  helpers=$base/compose
  while (($#)); do
    case $1 in
      --install-dir) explicit=${2:?Missing install directory}; shift 2;;
      --site) [[ $action == upgrade ]] || die 'Unexpected --site'; site_upgrade=true; shift;;
      --preflight) preflight=true; shift;;
      --backup-id) backup_id=${2:?Missing backup ID}; shift 2;;
      --bundle) [[ $action == upgrade ]] || die 'Unexpected --bundle'; bundle=${2:?Missing bundle}; shift 2;;
      --drain-timeout) [[ $action == stop || $action == upgrade ]] || die 'Unexpected --drain-timeout'
        timeout=${2:?Missing timeout}; shift 2;;
      -h|--help) usage; return;;
      *) die "Unknown argument $1";;
    esac
  done
  if $site_upgrade; then
    [[ -z $bundle ]] || die 'Run --site from the extracted target bundle without --bundle'
    bundle=$base
    for item in site_upgrade.sh upgrade_files.sh compose/{image-check,upgrade_host.py,upgrade_sync.py,upgrade_database.py,site_backup.py,site_migration.py,migrate_resources.py}; do
      [[ -s $base/$item ]] || die "Missing site upgrade tool: $item"
    done
  elif $preflight || [[ -n $backup_id ]]; then
    die 'Use --preflight or --backup-id with --site'
  fi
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
  if $site_upgrade || [[ $action == status ]]; then
    local lock_mode=-x
    if [[ $action == status ]]; then lock_mode=-s; fi
    if ! flock -n "$lock_mode" 9; then
      echo "Local operation in progress: $site" >&2
      if [[ -s $site/.upgrade.log ]]; then tail -n 12 "$site/.upgrade.log"; fi
      exit 75
    fi
  else
    flock -x 9
  fi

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
  if $site_upgrade; then (cd "$base" && sha256sum -c --quiet SHA256SUMS); fi
  journal=$site/.upgrade-state
  if [[ $action == status ]]; then
    # status never verifies or exports images: it reports the containers on
    # this host and compares them with the recorded installation.
    docker info >/dev/null 2>&1 || die 'Docker daemon is unavailable on this host'
    text=$(container_roles) || die "Cannot read Compose containers for $project"
  else
    # start, stop, upgrade and verify all repair missing receipts here so
    # fast-only checks in deploy.sh and site_upgrade.sh never fail afterwards.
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
