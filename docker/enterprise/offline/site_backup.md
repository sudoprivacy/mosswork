# 多 Worker 站点备份与隔离恢复

控制台的应用归档标记为 `scope=application`。它保留业务库、共享资源、已发布专家快照和所选的本机目录。数据库模式的共享内容随业务库备份，S3 模式另存清单引用的对象。新归档在还原前校验数据库和关键资源文件。旧归档缺少专家快照标记时，保留目标的本地快照。应用归档不负责跨机采集通信库、媒体、Worker 草稿及沙箱卷。

使用 `site_backup.py` 进行停写后的全站采集。每台主机需要 Python 3.12 以上。数据库协调机还需与服务器兼容的 `pg_dump`、`psql` 和 `pg_restore`。使用 S3 时，协调机上运行同版 mosswork Python 环境，设置与源站一致的 `MOSSWORK_SOURCE_S3_BUCKET`、`MOSSWORK_SOURCE_S3_ENDPOINT` 和访问凭据。确保备份和恢复目录有足够空间。数据库连接由环境提供，`MOSSWORK_DATABASE_URL` 指向业务库，`MOSSWORK_IM_DATABASE_URL` 指向通信库，均使用 PostgreSQL URI。

## 采集

1. 在入口停止新请求，暂停调度和后台写入，处置未结束及状态不明的任务，确认应用、Worker、通信服务和沙箱已停止，保留两库及对象存储。脚本检查运行状态和 PostgreSQL 写入统计，两者无法代替停写。采集期间若发生写入，应废弃整批并重新生成计划。
2. 在协调机使用安装记录中的站点标识生成计划，并将**同一份**计划发到各节点。既有 `offline_site` 记录时，标识须与数据库相同。准备受限且独立于原始数据的备份目录，示例以 `/backup` 为根。

```sh
python site_backup.py plan --site "$SITE" --out /backup/plan.json
```

3. 在各机分别执行以下对应命令。目录为示例，必须替换成原始角色目录、通信媒体和真实卷的挂载点。按计划中的 `workers` 及 `placements[].volume_name` 列出全部节点和非空卷名。每个角色根目录应覆盖本站对应的持久化资料、配置、草稿和可恢复的插件发布包。独立保存的站点密钥、部署参数和外部工作区需另行加密保管，使用本批次号关联。归档可含凭据，存储和传输时必须加密并限制读取权限。

```sh
python site_backup.py collect --plan /backup/plan.json --out /backup/parts \
  --role control=/data/control --role web=/data/web --role edge=/data/edge \
  --role communication=/data/communication

python site_backup.py collect --plan /backup/plan.json --out /backup/parts \
  --role worker-a=/data/worker-a

python site_backup.py collect --plan /backup/plan.json --out /backup/parts \
  --role worker-b=/data/worker-b --volume "$VOLUME_NAME=$MOUNTPOINT"
```

4. 保持停写，在协调机最后采集两库和外部对象。合并各机 `parts` 下的归档与对应的 JSON 收据，禁止覆盖同名组件。执行完整校验后，按部署流程重启原站。Worker 应按原有停机证明与启动标识要求重新启动。

```sh
python site_backup.py collect --plan /backup/plan.json --out /backup/parts --databases
python site_backup.py verify --plan /backup/plan.json --input /backup/parts
```

验证失败会列出缺失、错批或损坏的组件。保留失败记录，确认仍在同一停写窗口后才能补采。清单和收据请置于可信的备份存储中，文件摘要只能校验完整性，无法防止同时篡改清单和数据。校验成功仅表示所列组件齐备。

## 隔离恢复

5. 在与生产隔离的环境重新设置两个连接串，指向**两个不同的空库**。S3 模式改用隔离的目标桶，确保没有生产写权限。目标目录必须尚不存在。去掉 `--databases` 可仅解包文件进行检查。

```sh
python site_backup.py restore --plan /backup/plan.json --input /backup/parts \
  --target /recovery/site --databases
```

6. 只有所有步骤成功后才会生成 `restore.json`。两个数据库各自使用独立事务。任一步失败后，使用全新的隔离目标重试。恢复后会清零节点租约、删除旧插件报告，并保留节点状态、启动标识和停机证据。Worker 重新上线后才会产生新报告。按原始角色和卷映射将 `role-*` 与 `volume-*` 内容放回对应位置，检查文件所有者、目录权限、站点密钥、插件摘要和媒体。工具不启动服务，也不变更执行权。
7. 确认旧执行器无法写入，再按既有恢复流程接管。断开原始磁盘后验证登录、权限、会话、工作区读写、技能执行、跨节点专家安装、知识库检索和通信媒体。只有外部密钥及配置可用且演练通过，才能把这一批列为完整的站点恢复点。
