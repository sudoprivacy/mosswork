#!/usr/bin/env bash
# Estimate and archive the same local sources. Only archive after writers stop.
backup_site_files() (
  set -eo pipefail
  umask 077
  unset TAR_OPTIONS
  local data config role content entry node volume agent root='' mount details stage
  local final=$backup_dir/files plan=$backup_dir/volumes.tsv
  local -a files=(installed.json site.fingerprint) paths=(.moss-site) exclusions=()
  local -a archives=(site.tar.gz data.tar.gz) mounts=()

  directory() {
    [[ $1 == /* && $1 != / && -d $1 && $(realpath "$1") == "$1" ]] ||
      die "Missing or unsafe backup source: $1"
  }
  regular() { [[ -f $1 && ! -L $1 ]] || die "Missing or unsafe backup file: $1"; }
  directory "$site"
  if [[ ${1:-} == --estimate ]]; then
    plan=$(mktemp)
    trap "rm -f -- $(printf '%q' "$plan")" EXIT
    if ((${#workers[@]})); then site_task volumes > "$plan"; fi
  else
    directory "$backup_dir"
  fi
  regular "$plan"
  regular "$site/installed.json"
  regular "$site/site.fingerprint"
  [[ -s $site/site.fingerprint ]] || die "Empty site fingerprint"
  config=$(realpath "$settings")
  [[ $config == "$site/.env" || $config == "$site/site.env" ||
     $config == "$site/.runtime/.env" || $config == "$site/.runtime/issued.env" ]] ||
    die "Unexpected site configuration"
  [[ "moss-$(sed -n 's/^SITE_ID=//p' "$config")" == "$project" ]] || die "Backup project mismatch"
  data=$(sed -n 's/^DATA_ROOT=//p' "$config")
  directory "$data"
  regular "$data/.moss-site"
  cmp -s "$site/site.fingerprint" "$data/.moss-site" || die "Wrong DATA_ROOT for $project"

  # Limit the site archive to persistent state. The installation root can also
  # contain releases, DATA_ROOT, and the destination upgrade-backups directory.
  [[ -f $site/docker-compose.yml || -f $site/compose.json ]] || die "Missing Compose model"
  for entry in .env site.env .runtime/.env .runtime/issued.env .runtime/worker-config-pending.json \
      docker-compose.yml compose.json storage.json pending-render.json \
      authority.json initial-admin customer-pg.json customer-pg.bound pg-ca enrollment tls \
      config/site.env secrets VERSION .dynamic-workers .active-version .installed; do
    if [[ -L $site/$entry ]]; then
      case $entry:$(readlink "$site/$entry") in
        .env:site.env) regular "$site/site.env";;
        site.env:.env) regular "$site/.env";;
        *) die "Unexpected configuration link: $entry";;
      esac
    elif [[ ! -e $site/$entry ]]; then
      continue
    fi
    files+=("$entry")
  done
  for entry in "$site"/.initialized-*; do
    [[ -e $entry || -L $entry ]] || continue
    regular "$entry"
    files+=("${entry##*/}")
  done
  # Don't let GNU tar's unanchored exclusions remove similarly named user files.
  if [[ $(tar --version) == *'GNU tar'* ]]; then exclusions+=(--anchored); fi
  exclusions+=(--exclude=pg/data)
  for role in "${roles[@]}"; do
    [[ $role =~ ^[a-z][a-z0-9-]{0,47}$ ]] || die "Invalid backup role"
    directory "$data/$role"
    case $role in
      pg) content=data;;
      edge) content=nginx;;
      communication) content=media;;
      *) content=app; exclusions+=("--exclude=$role/app/backups");;
    esac
    directory "$data/$role/$content"
    if [[ $role != pg && ( -e $site/storage.json || -e $data/$role/$content/.moss-volume ) ]]; then
      regular "$data/$role/$content/.moss-volume"
      { cat "$site/site.fingerprint"; printf %s "$role"; } |
        cmp -s - "$data/$role/$content/.moss-volume" || die "Wrong role volume: $role"
    fi
    paths+=("$role")
    if [[ -e $site/.stopped-$role ]]; then
      regular "$site/.stopped-$role"
      files+=(".stopped-$role")
    fi
    if [[ $role == web && -d $data/desktop-clients ]]; then
      directory "$data/desktop-clients"
      paths+=(desktop-clients)
    fi
  done
  for entry in "${paths[@]}"; do
    [[ $backup_dir != "$data/$entry" && $backup_dir != "$data/$entry"/* ]] || die "Recursive role backup"
  done

  # The placement plan is site-wide. Never look up a remote Worker's volume.
  awk -F '\t' 'NF != 3 || seen[$2]++ {exit 1}' "$plan" || die "Invalid workspace inventory"
  while IFS=$'\t' read -r node volume agent || [[ -n $node ]]; do
    [[ $node =~ ^[a-z][a-z0-9-]{0,47}$ && $volume =~ ^mosswork_workspace_[a-f0-9]{24}$ &&
       $agent =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]*$ ]] || die "Invalid workspace identity"
    [[ " ${workers[*]} " == *" $node "* ]] || continue
    if [[ -z $root ]]; then root=$(docker info -f '{{.DockerRootDir}}'); directory "$root"; fi
    mount=$root/volumes/$volume/_data
    details=$(docker volume inspect -f '{{.Name}} {{.Driver}} {{if .Options}}custom{{else}}plain{{end}} {{index .Labels "mosswork.agent.id"}} {{.Mountpoint}}' "$volume")
    [[ $details == "$volume local plain $agent $mount" ]] || die "Unverified workspace: $volume"
    directory "$mount"
    [[ $backup_dir != "$mount" && $backup_dir != "$mount"/* ]] || die "Recursive workspace backup"
    [[ -n $(find "$mount" -mindepth 1 -maxdepth 1 -print -quit) ]] || die "Empty workspace: $volume"
    mounts+=("$mount")
    archives+=("volume-$volume.tar.gz")
  done < "$plan"

  if [[ ${1:-} == --estimate ]]; then
    # Count apparent file sizes plus tar metadata without reading file contents.
    # Match the anchored tar exclusions, including PGDATA and nested backups.
    local -a prune=() race=() sizes=(-printf '%s\n')
    if [[ $(uname -s) == Darwin ]]; then
      sizes=(-exec stat -f %z '{}' +)
    elif [[ $(find --version 2>/dev/null) == *'GNU findutils'* ]]; then
      race=(-ignore_readdir_race)
    fi
    for entry in "${exclusions[@]}"; do
      if [[ $entry == --exclude=* ]]; then prune+=(-path "${entry#--exclude=}" -prune -o); fi
    done
    {
      (cd "$site" && find "${files[@]}" "${race[@]}" "${sizes[@]}") || exit 1
      (cd "$data" && find "${paths[@]}" "${race[@]}" "${prune[@]}" "${sizes[@]}") || exit 1
      for mount in "${mounts[@]}"; do find "$mount" "${race[@]}" "${sizes[@]}" || exit 1; done
    } | awk '{bytes += $1 + 1536} END {printf "%.0f\n", int((bytes + 1023) / 1024)}' ||
      die '备份空间扫描失败，请检查路径和读取权限。若站点文件正在变化，请重试预检。'
    # Some find versions also ignore a disappearing starting path.
    for entry in "${files[@]/#/$site/}" "${paths[@]/#/$data/}" "${mounts[@]}"; do
      [[ -e $entry ]] || die "备份来源已消失，请核对后重试预检：$entry"
    done
    exit
  fi

  identity() {
    printf '%s\n' "$project" "$backup_id" "$prefix" "$site" "$data" "${roles[*]}"
    cat "$site/site.fingerprint"
    sha256sum < "$plan"
  }
  verify() (
    cd "$1"
    for entry in identity SHA256SUMS "${archives[@]}"; do regular "$entry"; done
    identity | cmp -s - identity || die "Backup belongs to another batch"
    sha256sum identity "${archives[@]}" | cmp -s - SHA256SUMS || die "Corrupt local backup"
  )
  if [[ -e $final || -L $final ]]; then
    directory "$final"
    verify "$final"
    exit
  fi

  stage=$(mktemp -d "$backup_dir/.files.XXXXXXXX")
  # EXIT can run after the function's local variables go out of scope.
  trap "rm -rf -- $(printf '%q' "$stage")" EXIT
  identity > "$stage/identity"
  pack() {
    local dest=$stage/$1 source=$2
    shift 2
    tar --numeric-owner --acls --xattrs -czf "$dest" -C "$source" "$@" || exit $?
    tar -tzf "$dest" >/dev/null || exit $?
  }
  pack site.tar.gz "$site" "${files[@]}"
  pack data.tar.gz "$data" "${exclusions[@]}" "${paths[@]}"
  for mount in "${mounts[@]}"; do
    volume=${mount%/_data}
    pack "volume-${volume##*/}.tar.gz" "$mount" .
  done
  (cd "$stage" && sha256sum identity "${archives[@]}" > SHA256SUMS)
  verify "$stage"
  mv "$stage" "$final"
)
