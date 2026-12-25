#!/usr/bin/env bash
# Sourced by lifecycle.sh in the verified target bundle, under the host deploy lock.
preflight_site() {
  local data kind bytes current available needed=1048576
  data=$(sed -n 's/^DATA_ROOT=//p' "$settings")
  docker_root=$(docker info -f '{{.DockerRootDir}}')
  [[ -d $data && -d $docker_root ]] || die "Missing DATA_ROOT or Docker storage"
  for kind in app im pg edge; do
    case "$kind" in
      im) [[ " ${services[*]} " =~ ' communication '|' control ' ]] || continue;;
      pg|edge) [[ " ${services[*]} " == *" $kind "* ]] || continue;;
    esac
    verified_image "$release" "$kind" --fast >/dev/null || die "Cannot verify current $kind image"
    if ! current=$(verified_image "$source" "$kind" --optional --fast 2>/dev/null); then
      die "Cannot verify target $kind image"
    fi
    if [[ -z $current ]]; then
      bytes=$(bundle_image_bytes "$source" "$kind")
      needed=$((needed + (bytes + 1023) / 1024))
      # The app is already loaded when we measure free backup space below.
      if [[ $kind != app ]]; then pending_images=$((pending_images + (bytes + 1023) / 1024)); fi
    fi
  done
  available=$(df -Pk -- "$docker_root" | awk 'END { print $4 }')
  ((available >= needed)) || die "Docker storage needs $needed KiB, available $available KiB"
  available=$(df -Pk -- "$data" | awk 'END { print $4 }')
  ((available >= 1048576)) || die "Less than 1 GiB available in $data"
}

preflight_backup_space() {
  local destination=$site db=0 files=0 available needed
  if [[ -d $site/upgrade-backups ]]; then destination=$site/upgrade-backups; fi
  if [[ -d $backup_dir ]]; then destination=$backup_dir; fi
  if has_role control; then
    db=$(site_task preflight)
    [[ $db =~ ^[0-9]+$ ]] || die '无法估算数据库备份空间，请检查预检输出'
    if [[ -d $backup_dir/databases ]]; then db=0; fi
  fi
  if [[ ! -d $backup_dir/files ]]; then
    files=$(backup_site_files --estimate)
    [[ $files =~ ^[0-9]+$ ]] || die '无法估算文件和工作区备份空间'
  fi
  needed=$((1048576 + files + db))
  if [[ $(df -Pk -- "$destination" | awk 'END {print $1}') == "$(df -Pk -- "$docker_root" | awk 'END {print $1}')" ]]; then
    needed=$((needed + pending_images))
  fi
  available=$(df -Pk -- "$destination" | awk 'END {print $4}')
  [[ $available =~ ^[0-9]+$ && $available -ge $needed ]] ||
    die "备份分区 $destination 预计需要 $needed KiB，可用 $available KiB。请先扩容或释放空间。"
  echo "备份分区 $destination 预计需要 $needed KiB（含 1 GiB 预留），可用 $available KiB。"
}

has_role() { [[ " ${roles[*]} " == *" $1 "* ]]; }

# This short-lived container uses the original signed enrollment credentials.
# Writable mounts are limited to the output of each operation.
site_task() {
  local joined
  local -a mounts=()
  joined=$(IFS=,; echo "${roles[*]}")
  if [[ $1 == dump ]]; then mounts+=(-v "$backup_dir:/backup"); fi
  if [[ $1 == convert ]]; then mounts+=(-v "$conversion:/conversion"); fi
  if [[ $1 == worker-capacity ]]; then
    mounts+=(-v "$prefix/config:/operator:ro" -v "$2:/output")
  fi
  if [[ -n ${conversion:-} ]]; then mounts+=(-e MOSS_CONVERT_SITE=1); fi
  docker run --rm --network host --pull never --read-only --user 0 \
    --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE --security-opt no-new-privileges \
    --tmpfs /tmp --tmpfs /run/secrets:mode=0700 \
    -v "$site:/site:ro" -v "$settings:/installed.env:ro" -v "$source/compose:/migration:ro" \
    "${mounts[@]}" --entrypoint python "$upgrade_image" /migration/upgrade_host.py \
    "$1" "${project#moss-}" "$digest" "$current_version" "$backup_id" "$joined"
}

select_backup() {
  local prior saved_id file=$site/.upgrade-backup
  if [[ -f $journal && -s $file ]] && read -r prior saved_id < "$file" && [[ $prior == "$digest" ]]; then
    [[ -z $backup_id || $backup_id == "$saved_id" ]] || die 'Resume the same backup batch'
    backup_id=$saved_id
  fi
  backup_id=${backup_id:-auto-$digest}
  [[ $backup_id =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$ ]] || die 'Invalid backup ID'
  backup_dir=$site/upgrade-backups/$backup_id
  [[ ! -L $site/upgrade-backups && ! -L $backup_dir ]] || die "Unexpected backup symlink"
  [[ ! -e $backup_dir || -f $journal ]] || die "Backup directory already in use: $backup_dir"
}

migration_task() {
  local service=$1 operation=$2
  "${compose[@]}" --profile bootstrap run --rm --no-deps -T \
    -v "$target/compose:/migration:ro" --entrypoint python "$service" \
    -u /migration/site_migration.py "$operation" --site "${project#moss-}" --bundle "$digest" \
    --source "$current_version" --backup-id "$backup_id"
}

stage_site() {
  local worker
  if has_role control; then
    if [[ -n ${conversion:-} ]]; then site_task adopt-workers; fi
    "${installer[@]}" --role control --migrate-only
  fi
  for worker in "${workers[@]}"; do
    "${installer[@]}" --role worker --node "$worker" --defer-init
  done
  compose=(docker compose --env-file "$settings" -p "$project" -f "$site/docker-compose.yml")
  if has_role control; then
    migration_task initialize begin
  fi
}

migrate_site() {
  local worker pid result=0 service=''
  local -a jobs=()
  stage_site
  for worker in "${workers[@]}"; do
    service=migration_$worker
    migration_task "$service" worker &
    jobs+=("$!")
  done
  if has_role control; then
    service=initialize
    echo 'Waiting for Worker reports'
    migration_task initialize control &
    jobs+=("$!")
  fi
  for pid in "${jobs[@]}"; do wait "$pid" || result=$?; done
  if ((result != 0)); then
    echo 'Resource migration unfinished. Correct the reported issue and resume the same bundle.' >&2
    return "$result"
  fi
  if [[ -n $service ]]; then migration_task "$service" ready; fi
}

wait_site_health() {
  local result deadline=$((SECONDS + 3600))
  until migration_task initialize health; do
    result=$?
    if ((result != 75 || SECONDS >= deadline)); then
      echo 'Worker or index readiness incomplete. Resume after repair.' >&2
      return "$result"
    fi
    sleep 10
  done
}

local_snapshot() {
  if ((${#workers[@]})); then
    site_task volumes > "$backup_dir/.volumes"
  else
    : > "$backup_dir/.volumes"
  fi
  mv -f -- "$backup_dir/.volumes" "$backup_dir/volumes.tsv"
  backup_site_files
}

# Keep the public Web stopped until the private Control route and Workers are ready.
site_stage() {
  local worker revoked='' output
  case $1 in
    joined) ;;
    drained)
      stop_services web
      stop_workers;;
    stopped) stop_services edge control communication;;
    files) local_snapshot;;
    backup) if has_role control; then site_task dump; fi;;
    database)
      write_record "$journal" "restore $record"
      if [[ -n ${conversion:-} ]]; then write_record "$site/.dynamic-workers" "$digest"; fi
      if has_role pg; then "${installer[@]}" --role pg; fi;;
    migrated) migrate_site;;
    control)
      if has_role communication; then "${installer[@]}" --role communication; fi
      if has_role control; then "${installer[@]}" --role control; fi
      if has_role edge; then MOSS_SITE_INTERNAL_EDGE=1 "${installer[@]}" --role edge; fi;;
    online)
      if ((${#workers[@]})); then revoked=$(site_task revoked-workers); fi
      if ((${#workers[@]})) && [[ -z ${conversion:-} && -f $prefix/config/site.env ]]; then
        [[ ! -L $prefix/config && ! -L $prefix/config/site.env ]] || die '请核对 Worker 配置路径'
        output=$(mktemp -d "$site/.capacity.XXXXXXXX")
        site_task worker-capacity "$output"
        if [[ -f $output/worker.json ]]; then mv -f "$output/worker.json" "$site/secrets/worker.json"; fi
        if [[ -f $output/env ]]; then mv -f "$output/env" "$settings"; fi
        rmdir "$output"
      fi
      for worker in "${workers[@]}"; do
        if [[ " $revoked " == *" $worker "* ]]; then
          echo "Worker $worker 已撤销授权，保留工作区并继续停用。"
          continue
        fi
        "${installer[@]}" --role worker --node "$worker"
      done;;
    healthy) if has_role control; then wait_site_health; fi;;
    published) if has_role web; then "${installer[@]}" --role web; fi;;
  esac
}

coordinate_site() {
  local stage completed='' progress=$backup_dir/progress
  local -a installer=(bash "$source/deploy.sh" --install-dir "$prefix")
  export MOSS_DEPLOY_LOCK_HELD=1 MOSS_UPGRADE_OUTER_COMMIT=1 MOSS_SITE_UPGRADE_BACKUP_ID="$backup_id"
  if [[ $site != "$prefix" ]]; then
    export MOSS_SITE_DIR="$site" MOSS_RELEASE_DIR="$prefix"
  else
    unset MOSS_SITE_DIR MOSS_RELEASE_DIR
  fi
  # A standalone reverse proxy has no database credentials or business data.
  if [[ ${roles[*]} == edge ]]; then
    local_snapshot
    write_record "$journal" "restore $record"
    if [[ -n ${conversion:-} ]]; then write_record "$site/.dynamic-workers" "$digest"; fi
    MOSS_SITE_INTERNAL_EDGE=1 "${installer[@]}" --role edge
    finish_upgrade
    return
  fi
  if [[ -f $progress ]]; then read -r completed < "$progress"; fi
  for stage in joined drained stopped files backup database migrated control online healthy published; do
    if [[ $stage == control ]]; then export MOSS_SITE_MIGRATED=1; fi
    if [[ -n $completed ]]; then
      if [[ $stage == "$completed" ]]; then completed=''; fi
      continue
    fi
    echo "Site upgrade: $stage"
    site_stage "$stage"
    site_task "$stage"
    write_record "$progress" "$stage"
  done
  [[ -z $completed ]] || die "Unexpected resume stage: $completed"
  if has_role edge; then "${installer[@]}" --role edge; fi
  finish_upgrade
}

cleanup_site() {
  if [[ $cleanup == abort ]]; then
    [[ $phase == stop && ! -e $backup_dir/progress ]] ||
      die '升级已离开 joined 等待阶段，请继续原批次或按整站备份恢复'
  fi
  if [[ -n ${conversion:-} && -e $site/.dynamic-workers ]]; then
    [[ ! -L $site/.dynamic-workers && $(cat "$site/.dynamic-workers") == "$digest" ]] ||
      die '本机动态节点标记与升级包不匹配，拒绝自动删除'
  fi
  site_task "$cleanup"
  if [[ -n ${conversion:-} ]]; then
    rm -f -- "$site/.dynamic-workers" "$conversion/site.env"
    if [[ -d $conversion ]]; then rmdir "$conversion"; fi
  fi
  rm -f -- "$journal" "$site/.upgrade-backup"
  echo "已清理本机批次 $backup_id。保留原备份和日志，重新升级时请指定新的 --backup-id。"
}

run_site_upgrade() {
  local pid code=0 log=$site/.upgrade.log backup_dir upgrade_image docker_root pending_images=0
  select_backup
  if ! $preflight; then clear_abort_request "$digest $backup_id"; fi
  if [[ -z ${cleanup:-} ]]; then preflight_site; fi
  if ! upgrade_image=$(verified_image "$source" app --optional --fast); then
    die 'Cannot verify target app image'
  fi
  if [[ -z $upgrade_image ]]; then
    docker load -i "$source/images/app.tar.gz"
    gzip -dc -- "$source/images/app.tar.gz" |
      "$source/compose/image-check" --cache "$site/.image-checks" --verify-archive - "$source/images.tsv" app >/dev/null
    upgrade_image=$(verified_image "$source" app --fast)
  fi
  if [[ -z ${cleanup:-} && -n ${conversion:-} && ! -f $conversion/site.env ]] &&
     { ! $preflight || [[ -e $prefix/config/site.env ]]; }; then
    install -d -m 0700 "$conversion"
    site_task convert
  fi
  if [[ -n ${conversion:-} && -e $prefix/config/site.env ]]; then
    [[ ! -L $prefix/config/site.env ]] && cmp -s "$conversion/site.env" "$prefix/config/site.env" ||
      die "拒绝覆盖 $prefix/config/site.env，请先核对文件归属"
  fi
  if [[ -n ${cleanup:-} ]]; then
    cleanup_site
    return
  fi
  site_task validate
  if [[ $phase == stop ]]; then preflight_backup_space; fi
  if $preflight; then
    echo "Preflight passed: $project ($current_version -> $version), roles: ${roles[*]}"
    return
  fi
  if [[ ! -f $journal ]]; then write_record "$journal" "$phase $record"; fi
  write_record "$site/.upgrade-backup" "$digest $backup_id"
  install -d -m 0700 "$backup_dir"
  # The child keeps fd 9 (the deployment lock) until activation, even on SSH hangup.
  echo "Site upgrade in progress. Run the same command on each host. Backup: $backup_dir. Log: $log"
  : > "$log"
  (
    trap '' HUP
    coordinate_site
  ) </dev/null >>"$log" 2>&1 &
  pid=$!
  tail --pid="$pid" -n +1 -f "$log" &
  local reader=$!
  wait "$pid" || code=$?
  wait "$reader" || true
  return "$code"
}
