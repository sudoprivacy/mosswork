"""Run a fixed upgrade operation with this host's signed installation material."""

import json
import os
import re
import sys
import time
from dataclasses import asdict
from pathlib import Path
from urllib.parse import unquote, urlsplit

from provisioning import atomic, config, material, require, sandbox_network
from render import pg_connection


def legacy_config(settings, targets, materials):
    """Project this host's existing grants without reissuing credentials or changing TLS."""
    nodes = [name for name in targets if name in settings["WORKERS"]]
    fields = {
        "SITE_ID": settings["SITE_ID"],
        "ROLES": ",".join(dict.fromkeys("worker" if t in nodes else t for t in targets)),
        "DATA_ROOT": settings["DATA_ROOT"],
        "DYNAMIC_WORKERS": "1",
    }
    for key in ("PUBLIC_URL", "CONTROL_ENDPOINT", "WEB_ENDPOINT", "IM_ENDPOINT"):
        fields[key] = settings[key]
    fields["WORKER_JOIN_URL"] = settings["CONTROL_URL"]
    if nodes:
        fields["MOSSWORK_SANDBOX_NETWORK"] = sandbox_network(settings)
    if "pg" in targets:
        fields["PG_PORT"] = settings["PG_ENDPOINT"].rsplit(":", 1)[1]
    for prefix, purpose, secret, user, db in (
        ("DB_", "business", "db", "mosswork_app", "mosswork"),
        ("IM_DB_", "communication", "im_db", "im_app", "mosswork_im"),
    ):
        for value in materials:
            if secret in value:
                host, port = settings["PG_ENDPOINT"].rsplit(":", 1)
                password = value[secret]
            elif purpose + "_pg" in value:
                url = urlsplit(value[purpose + "_pg"]["url"])
                host, port = url.hostname, url.port or 5432
                user, password, db = map(unquote, (url.username, url.password, url.path[1:]))
            else:
                continue
            for key, part in zip(
                ("HOST", "PORT", "NAME", "USER", "PASSWORD"),
                (host, port, db, user, password),
                strict=True,
            ):
                fields[prefix + key] = str(part)
            break
    if len(nodes) == 1:
        node = settings["WORKERS"][nodes[0]]
        fields.update(WORKER_ID=node["id"], WORKER_IP=node["ip"], WORKER_PORT=node["port"])
        for key in (
            "sandbox_slots",
            "tasks_per_sandbox",
            "sandbox_memory",
            "sandbox_cpus",
            "sandbox_pids_limit",
        ):
            if key in node:
                fields[key.upper()] = node[key]
    elif nodes:
        fields["WORKER_IDS"] = ",".join(nodes)
        for index, name in enumerate(nodes, 1):
            fields[f"WORKER_{index}_SANDBOX_SLOTS"] = settings["WORKERS"][name]["sandbox_slots"]
    require(
        not any("\n" in str(value) or "\r" in str(value) for value in fields.values()),
        "原配置含多行字段，无法自动转换",
    )
    return (
        "# 原站点沿用已签发身份、数据库连接与证书，切勿按新站重新初始化。\n"
        + "".join(f"{key}={value}\n" for key, value in fields.items())
    ).encode()


def legacy_binding(conn):
    if not conn.execute("SELECT to_regclass('public.mosswork_offline_binding')").fetchone()[0]:
        return None
    rows = conn.execute(
        "SELECT fingerprint,purpose FROM public.mosswork_offline_binding"
    ).fetchall()
    require(len(rows) == 1 and rows[0][1] == "business" and rows[0][0], "原业务库用途不匹配")
    return rows[0][0]


def local_topology(settings, roles):
    """Read membership from the site database, never from a per-host Worker list."""
    import psycopg
    from check_customer_pg import managed_instance
    from upgrade_sync import database_url

    site = settings["SITE_ID"]
    local = settings.get("LOCAL_CONFIG") == "1"
    os.environ["MOSSWORK_DYNAMIC_WORKERS"] = "1"
    if local:
        os.environ["MOSSWORK_LOCAL_SITE"] = site
    if not (os.getenv("MOSSWORK_DATABASE_URL_FILE") or os.getenv("MOSSWORK_DATABASE_URL")):
        # Communication-only hosts follow the batch recorded by Control.
        return {}, "coordinated"
    with psycopg.connect(database_url("MOSSWORK_DATABASE_URL"), connect_timeout=5) as conn:
        conn.read_only = True
        require(
            conn.execute("SELECT identity FROM public.offline_site").fetchall() == [(site,)],
            "业务库站点身份不匹配，请检查 DB_HOST 和 SITE_ID",
        )
        row = conn.execute(
            "SELECT value FROM public.settings WHERE key='execution.workers'"
        ).fetchone()
        require(row, "业务库缺少执行节点记录，请核对原站点")
        workers = json.loads(row[0])
        if not local:
            return workers, settings["PG_MODE"]
        legacy = conn.execute(
            "SELECT value FROM public.settings WHERE key='execution.legacy_upgrade'"
        ).fetchone()
        if legacy:
            # A new Worker can join an upgraded site whose original Control still
            # uses signed credentials. Its PG mode must match that Control's batch.
            binding = legacy_binding(conn)
            require(
                set(roles) <= workers.keys()
                and conn.execute(
                    "SELECT value FROM public.settings WHERE key='execution.dynamic_site'"
                ).fetchone()
                == (site,)
                and json.loads(legacy[0]) == {"site": site, "business_binding": binding},
                "原站点数据库绑定或节点身份不匹配",
            )
            if binding:
                os.environ["MOSSWORK_OFFLINE_PG_FINGERPRINT"] = binding
                return workers, "customer"
            os.environ.pop("MOSSWORK_OFFLINE_PG_FINGERPRINT", None)
            return workers, "issued"
        instance = managed_instance(conn, site, "business")
        require(instance or "pg" not in roles, "PG 角色与数据库归属不符")
    if os.getenv("MOSSWORK_IM_DATABASE_URL_FILE"):
        with psycopg.connect(database_url("MOSSWORK_IM_DATABASE_URL"), connect_timeout=5) as im:
            require(
                managed_instance(im, site, "communication") == instance,
                "两库归属或内置 PostgreSQL 实例不一致",
            )
    return workers, "issued" if instance else "customer"


def adopt_workers(conn, settings, registry, batch, *, check_only=False):
    """Import the verified Control grant after backup, before dynamic initialization."""
    from octop.infra.execution.profiles import worker_resources

    site = settings["SITE_ID"]
    nodes = settings["WORKERS"]
    if not check_only:
        conn.execute("UPDATE execution_control SET id=id WHERE id=1")
    require(
        conn.execute("SELECT identity FROM public.offline_site").fetchall() == [(site,)],
        "原业务库站点身份不匹配",
    )
    saved = dict(
        conn.execute(
            "SELECT key,value FROM settings WHERE key IN "
            "('execution.dynamic_site','execution.legacy_upgrade','execution.upgrade_batch',"
            "'execution.workers','execution.worker_resources') OR key LIKE 'execution.enrollment.%'"
        ).fetchall()
    )
    expected = {name: f"http://{node['ip']}:{node['port']}" for name, node in nodes.items()}
    require(
        json.loads(saved.get("execution.workers", "{}")) == expected
        and set(registry) == nodes.keys() - set(settings["REVOKED_WORKERS"]),
        "原 Worker 拓扑或已签发的授权清单不匹配",
    )
    binding = legacy_binding(conn)
    require((settings["PG_MODE"] == "customer") == bool(binding), "原业务库绑定与部署方式不匹配")
    ownership = {"site": site, "business_binding": binding}
    require(
        saved.get("execution.upgrade_batch", batch) == batch,
        "原站点转换批次不匹配，请使用相同升级包和备份编号恢复",
    )
    policies = json.loads(saved.get("execution.worker_resources", "{}"))
    defaults = worker_resources(json.dumps(nodes))
    records = {
        "execution.dynamic_site": site,
        "execution.legacy_upgrade": json.dumps(ownership),
    }
    for name, origin in expected.items():
        token_hash = registry.get(name, "")
        if name in registry:
            require(re.fullmatch("[a-f0-9]{64}", token_hash), "原节点授权摘要无效")
        # Revoked nodes keep their placement and a non-authenticating empty digest.
        resources = policies.get(name, asdict(defaults[name]))
        records["execution.enrollment." + name] = json.dumps(
            {
                "request_id": "",
                "code_digest": "",
                "digest": token_hash,
                "desired": {"origin": origin, "resources": resources},
            }
        )
    existing = {
        k: v for k, v in saved.items() if k in records or k.startswith("execution.enrollment.")
    }
    require(
        not existing or (existing == records and saved.get("execution.upgrade_batch") == batch),
        "原站点转换记录与授权清单不匹配，请恢复原批次",
    )
    if check_only or existing:
        return
    conn.execute(
        "INSERT INTO settings(key,value) VALUES('execution.upgrade_batch',%s) "
        "ON CONFLICT(key) DO NOTHING",
        (batch,),
    )
    require(
        conn.execute("SELECT value FROM settings WHERE key='execution.upgrade_batch'").fetchone()[0]
        == batch,
        "原站点转换批次不匹配",
    )
    for key, value in records.items():
        conn.execute("INSERT INTO settings(key,value) VALUES(%s,%s)", (key, value))


def upgrade_capacity(conn, batch, settings, targets, operator, installed, output):
    """Reconcile only container counts while the upgrade owns the stopped Workers."""
    from legacy_config import effective_worker, fields, quotas
    from local_config import read_fields
    from provisioning import DEFAULT_SANDBOX_SLOTS, encode, normalize_worker

    local = settings.get("LOCAL_CONFIG") == "1"
    values = read_fields(operator) if local else fields(operator.read_bytes())
    workers = settings["WORKERS"]
    nodes = [name for name in workers if name in targets]
    if len(nodes) == 1:
        require(values.get("WORKER_ID") == nodes[0], "请核对 WORKER_ID")
    else:
        require(values.get("WORKER_IDS") == ",".join(nodes), "请核对 WORKER_IDS")
    overrides = json.loads(settings.get("WORKER_OVERRIDES", "{}"))
    changed = False
    for index, node in enumerate(nodes, 1):
        prefix = f"WORKER_{index}_" if len(nodes) > 1 else ""
        limit = int(values.get(prefix + "SANDBOX_SLOTS") or DEFAULT_SANDBOX_SLOTS)
        entry = effective_worker(settings, node, workers[node])
        desired = normalize_worker({**entry, "sandbox_slots": limit})
        key = "execution.enrollment." + node
        row = conn.execute("SELECT value FROM settings WHERE key=%s FOR UPDATE", (key,)).fetchone()
        require(row, f"缺少节点登记 {node}")
        registration = json.loads(row[0])
        if not registration["digest"]:
            continue
        resources = registration["desired"]["resources"]
        if resources["sandbox_slots"] == limit and entry["sandbox_slots"] == limit:
            continue
        require(
            conn.execute(
                "SELECT value FROM settings WHERE key='execution.upgrade_batch' FOR UPDATE"
            ).fetchone()
            == (batch,)
            and conn.execute(
                "SELECT 1 FROM execution_nodes n JOIN execution_stops s "
                "ON s.node_id=n.node_id AND s.incarnation=n.incarnation "
                "WHERE n.role='worker' AND n.node_id=%s AND n.state='stopped'",
                (node,),
            ).fetchone(),
            f"请核对升级批次及 {node} 停止证明",
        )
        resources["sandbox_slots"] = limit
        conn.execute(
            "UPDATE settings SET value=%s WHERE key=%s", (encode(registration).decode(), key)
        )
        if local:
            workers[node] = desired
        else:
            overrides[node] = quotas(desired)
        changed = True
    if not changed:
        return
    if local:
        saved = json.loads((installed.parent / "secrets/worker.json").read_bytes())
        require(saved["node"] == nodes[0], "本机 Worker 身份不匹配")
        saved["resources"]["sandbox_slots"] = workers[nodes[0]]["sandbox_slots"]
        atomic(output / "worker.json", encode(saved))
    field = "WORKERS" if local else "WORKER_OVERRIDES"
    content = [
        line
        for line in installed.read_bytes().splitlines()
        if not line.startswith(field.encode() + b"=")
    ]
    content.append(
        field.encode() + b"='" + encode(list(workers.values()) if local else overrides) + b"'"
    )
    atomic(output / "env", b"\n".join(content) + b"\n")


def pending_join(conn, site, node, origin):
    """Only a redeemed dynamic join with no prior execution can await first startup."""
    row = conn.execute(
        "SELECT value FROM settings WHERE key=%s", ("execution.enrollment." + node,)
    ).fetchone()
    registration = json.loads(row[0]) if row else {}
    code = registration.get("code_digest", "")
    if not (
        registration.get("request_id")
        and re.fullmatch("[a-f0-9]{64}", code)
        and re.fullmatch("[a-f0-9]{64}", registration.get("digest", ""))
        and registration.get("desired", {}).get("origin") == origin
    ):
        return False
    row = conn.execute(
        "SELECT value FROM settings WHERE key=%s", ("execution.join_code." + code,)
    ).fetchone()
    issued = json.loads(row[0]) if row else {}
    if not (issued.get("used") and issued.get("site") == site and issued.get("node") == node):
        return False
    for key in ("execution.employee_nodes", "execution.worker_resources"):
        row = conn.execute("SELECT value FROM settings WHERE key=%s", (key,)).fetchone()
        if row and node in json.loads(row[0]):
            return False
    return not conn.execute(
        "SELECT 1 FROM settings WHERE key=%s "
        "UNION ALL SELECT 1 FROM execution_nodes WHERE node_id=%s "
        "UNION ALL SELECT 1 FROM execution_stops WHERE node_id=%s "
        "UNION ALL SELECT 1 FROM execution_node_capacity WHERE node_id=%s "
        "UNION ALL SELECT 1 FROM execution_placements WHERE node_id=%s "
        "UNION ALL SELECT 1 FROM execution_owners WHERE node_id=%s "
        "UNION ALL SELECT 1 FROM execution_workspaces WHERE node_id=%s "
        "UNION ALL SELECT 1 FROM execution_sandboxes WHERE node_id=%s "
        "UNION ALL SELECT 1 FROM execution_device_connections WHERE node_id=%s "
        "UNION ALL SELECT 1 FROM execution_runs WHERE node_id=%s "
        "UNION ALL SELECT 1 FROM source_package_owners WHERE node_id=%s "
        "UNION ALL SELECT 1 FROM source_draft_editors WHERE node_id=%s "
        "UNION ALL SELECT 1 FROM source_node_shards WHERE node_id=%s LIMIT 1",
        ("execution.starting." + node, *((node,) * 12)),
    ).fetchone()


def check_worker_generations(conn, workers, *, dynamic_site=None):
    registered = conn.execute(
        "SELECT node_id FROM execution_nodes WHERE role='worker' "
        "AND container_id<>'' AND incarnation<>''"
    ).fetchall()
    missing = sorted(set(workers) - {row[0] for row in registered})
    pending = []
    if (
        missing
        and dynamic_site
        and conn.execute("SELECT value FROM settings WHERE key='execution.dynamic_site'").fetchone()
        == (dynamic_site,)
    ):
        pending = [
            node for node in missing if pending_join(conn, dynamic_site, node, workers[node])
        ]
        missing = sorted(set(missing) - set(pending))
    require(
        not missing,
        f"以下节点缺少已登记的容器代次，无法核实停止证明：{', '.join(missing)}。"
        "已撤销授权的节点也须核对工作区归属和停止证明，请先核对旧站。",
    )
    return pending


def revoked_workers(conn, workers):
    revoked = []
    for name in workers:
        row = conn.execute(
            "SELECT value FROM settings WHERE key=%s", ("execution.enrollment." + name,)
        ).fetchone()
        require(row, f"节点 {name} 缺少登记信息，请检查 Control 迁移进度")
        digest = json.loads(row[0])["digest"]
        if digest == "":
            revoked.append(name)
        else:
            require(re.fullmatch("[a-f0-9]{64}", digest), f"节点 {name} 的授权摘要无效")
    return revoked


def is_auth_error(exc):
    if exc.sqlstate:
        return exc.sqlstate.startswith("28")
    # libpq may expose only the password prompt and translated server text.
    # used_password alone does not imply a rejected credential.
    if exc.pgconn is not None and exc.pgconn.needs_password:
        return True
    message = str(exc).lower()
    if re.search(r"\bsqlstate[\s:=\[]*28[a-z0-9]{3}\b", message):
        return True
    return any(
        hint in message
        for hint in (
            "authentication failed",
            "no password supplied",
            "pg_hba.conf",
            "password authentication",
            "密码认证失败",
            "口令认证失败",
        )
    )


def retry_postgres(operation, *, timeout=180):
    """Other hosts may reach the database barrier while PG is being recreated."""
    import psycopg

    deadline = time.monotonic() + timeout
    while True:
        try:
            return operation()
        except psycopg.OperationalError as exc:
            if is_auth_error(exc):
                raise SystemExit("PostgreSQL 认证失败，请核对数据库账号、密码及访问策略") from None
            if time.monotonic() >= deadline:
                raise SystemExit(
                    "等待 PostgreSQL 恢复超时。请检查数据库服务、网络、账号密码及访问策略，"
                    "确认可连接后使用原批次继续。"
                ) from None
            time.sleep(2)


def main():
    action, site, bundle, source, batch, roles = sys.argv[1:]
    settings = config(Path("/installed.env"))
    require(settings["SITE_ID"] == site, "Wrong upgrade site")
    targets = roles.split(",")
    local = settings.get("LOCAL_CONFIG") == "1"
    materials = [material(settings, target) for target in targets]
    if not local and action in {"validate", "convert"}:
        converted = legacy_config(settings, targets, materials)
        if action == "convert":
            atomic(Path("/conversion/site.env"), converted)
            return
    # Credentials never cross host boundaries or appear on the command line.
    for value in materials:
        for purpose, field in (("business", "db"), ("communication", "im_db")):
            if local and "pg" in targets and purpose + "_init" in value:
                from customer_pg import connection

                entry = dict(
                    value[purpose + "_init"],
                    host="127.0.0.1",
                    port=int(settings["PG_ENDPOINT"].rsplit(":", 1)[1]),
                )
                _, value[purpose + "_pg"] = connection(entry, purpose, Path("/site"), local=True)
            elif local and "pg" in targets:
                continue
            if field in value or purpose + "_pg" in value:
                env, _ = pg_connection(settings, value, Path("/run/secrets"), purpose)
                os.environ.update(env)
    if local or settings.get("DYNAMIC_WORKERS") == "1":
        workers, mode = retry_postgres(lambda: local_topology(settings, targets))
    else:
        mode = settings["PG_MODE"]
        workers = {
            name: f"http://{node['ip']}:{node['port']}"
            for name, node in settings["WORKERS"].items()
        }
    os.environ["MOSSWORK_WORKER_URLS"] = json.dumps(workers)
    if action in {"adopt-workers", "preflight", "revoked-workers", "worker-capacity"}:
        import psycopg
        from upgrade_sync import database_url

        def inspect():
            with psycopg.connect(database_url("MOSSWORK_DATABASE_URL"), connect_timeout=5) as conn:
                conn.read_only = action not in {"adopt-workers", "worker-capacity"}
                if action == "worker-capacity":
                    from manage import runtime_env_file

                    upgrade_capacity(
                        conn,
                        batch,
                        settings,
                        targets,
                        Path("/operator/site.env"),
                        runtime_env_file(Path("/site")),
                        Path("/output"),
                    )
                    return
                if action == "revoked-workers":
                    print(*revoked_workers(conn, settings["WORKERS"].keys() & set(targets)))
                    return
                if action == "preflight":
                    pending = check_worker_generations(
                        conn,
                        workers,
                        dynamic_site=site if os.getenv("MOSSWORK_DYNAMIC_WORKERS") else None,
                    )
                    if pending:
                        print(
                            "保留尚未首次启动的 Worker 登记：" + ", ".join(pending), file=sys.stderr
                        )
                    if local or (
                        Path("/site/.dynamic-workers").exists()
                        and not os.getenv("MOSS_CONVERT_SITE")
                    ):
                        return
                require(not local and "control" in targets, "只有原站点 Control 能迁移 Worker 授权")
                adopt_workers(
                    conn,
                    settings,
                    materials[targets.index("control")]["registry"],
                    batch,
                    check_only=action == "preflight",
                )

        retry_postgres(inspect)
        if action != "preflight":
            return
    args = [action, "--site", site, "--batch", batch]
    if action == "validate":
        return
    if action in ("preflight", "volumes", "dump"):
        script = "upgrade_database.py"
        if action == "dump":
            args[0] = "backup"
            args.append("--coordinated")
        args.extend(["--output", "/backup"])
    else:
        script = "upgrade_sync.py"
        if "web" in targets:
            args.extend(["--web-endpoint", settings["WEB_ENDPOINT"]])
        args.extend(
            [
                "--roles",
                roles,
                "--bundle",
                bundle,
                "--source",
                source,
                "--workers",
                ",".join(sorted(workers)),
                "--pg-mode",
                mode,
            ]
        )
    os.execv(sys.executable, [sys.executable, "-u", str(Path(__file__).with_name(script)), *args])


if __name__ == "__main__":
    main()
