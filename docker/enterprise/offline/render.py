"""Generate a host-local Compose project from verified recipient materials."""

import json
import os
import secrets
from urllib.parse import urlsplit

from checks import CONTAINER_PORTS, listeners
from provisioning import (
    STATE,
    atomic,
    encode,
    fingerprint,
    material,
    normalize_worker,
    require,
    sandbox_network,
    web_endpoints,
)

from octop.infra.execution.profiles import sandbox_limits


def health_command(command):
    return {
        "test": command,
        "interval": "5s",
        "timeout": "4s",
        "retries": 36,
        "start_period": "20s",
    }


def health(url):
    return health_command(["CMD", "curl", "-fsS", url + "/api/health/ready"])


def proxy(settings, role_root):
    blocks = ["map $http_upgrade $connection_upgrade { default upgrade; '' close; }"]
    discovery = settings.get("WEB_DISCOVERY") == "auto"
    peers = [] if discovery else web_endpoints(settings)
    if discovery or len(peers) > 1:
        upstream = "moss_web"
        blocks += [
            "upstream moss_web {",
            "zone moss_web 256k;",
            "least_conn;",
            *(f"server {peer} max_fails=1 fail_timeout=10s;" for peer in peers),
        ]
        if discovery:
            # The private Worker route must start before the first Web joins.
            cache = role_root / "discovery/peers.conf"
            if not cache.exists():
                atomic(cache, b"")
            blocks += ["server 127.0.0.1:1 down;", "include /run/moss-edge/peers.conf;"]
        blocks.append("}")
    else:
        upstream = peers[0]
    dynamic = settings.get("DYNAMIC_WORKERS") == "1"
    if dynamic:
        blocks.append("limit_req_zone $binary_remote_addr zone=worker_enrollment:1m rate=10r/m;")
    proxy_directives = [
        "proxy_set_header Host $http_host;",
        "proxy_http_version 1.1;",
        "proxy_buffering off;",
        "proxy_request_buffering off;",
        "proxy_read_timeout 3600s;",
    ]
    for side in ("public", "control"):
        url = urlsplit(settings[side.upper() + "_URL"])
        tls = url.scheme == "https"
        port = url.port or (443 if tls else 80)
        lines = [
            "server {",
            f"listen {port}" + (" ssl;" if tls else ";"),
            f"server_name {url.hostname};",
        ]
        if tls:
            for kind in ("cert", "key"):
                require(
                    (STATE / "tls" / f"{side}-{kind}.pem").is_file(),
                    f"Missing tls/{side}-{kind}.pem",
                )
            lines += [
                f"ssl_certificate /tls/{side}-cert.pem;",
                f"ssl_certificate_key /tls/{side}-key.pem;",
            ]
        if side == "public":
            lines += [
                "location = /_cluster { return 404; }",
                "location ^~ /_cluster/ { return 404; }",
                "location / {",
                "client_max_body_size 512m;",
                f"proxy_pass http://{upstream};",
                "proxy_set_header Upgrade $http_upgrade;",
                "proxy_set_header Connection $connection_upgrade;",
                "proxy_set_header X-Forwarded-Proto $scheme;",
                "proxy_set_header X-Forwarded-For $remote_addr;",
            ]
            if discovery:
                lines.append("error_page 502 =503 @no_web;")
            if discovery or len(peers) > 1:
                # Nginx never retries a transmitted POST/PATCH without non_idempotent.
                lines += [
                    "proxy_connect_timeout 2s;",
                    "proxy_next_upstream error timeout;",
                    "proxy_next_upstream_timeout 5s;",
                ]
            else:
                lines.append("proxy_next_upstream off;")
            lines += proxy_directives + ["}"]
            if discovery:
                lines.append("location @no_web { return 503; }")
        else:
            lines.append("proxy_next_upstream off;")
            allowed_workers = []
            if not dynamic:
                allowed_workers = [
                    f"allow {host};"
                    for host in sorted({item["ip"] for item in settings["WORKERS"].values()})
                ] + ["deny all;"]
            lines.append("location / { return 404; }")
            if dynamic:
                for action in ("join", "configure"):
                    lines += [
                        f"location = /_cluster/worker/{action} {{",
                        "limit_req zone=worker_enrollment burst=5 nodelay;",
                        "limit_req_status 429;",
                        "client_max_body_size 16k;",
                        "proxy_set_header X-Forwarded-For $remote_addr;",
                        f"proxy_pass http://{settings['CONTROL_ENDPOINT']};",
                        *proxy_directives,
                        "}",
                    ]
            for location in ("^~ /_cluster/worker/", "= /_cluster/market/object"):
                lines.append(f"location {location} {{")
                lines += allowed_workers
                lines += [
                    "proxy_set_header X-Forwarded-For $remote_addr;",
                    "client_max_body_size 2m;",
                    f"proxy_pass http://{settings['CONTROL_ENDPOINT']};",
                ]
                lines += proxy_directives + ["}"]
        lines.append("}")
        blocks.extend(lines)
    atomic(role_root / "nginx" / "site.conf", ("\n".join(blocks) + "\n").encode(), 0o644)


def pg_connection(settings, value, files, purpose):
    business = purpose == "business"
    variable = "MOSSWORK_DATABASE_URL" if business else "MOSSWORK_IM_DATABASE_URL"
    if settings["PG_MODE"] == "issued" and settings.get("LOCAL_CONFIG") != "1":
        user, secret, db = (
            ("mosswork_app", "db", "mosswork") if business else ("im_app", "im_db", "mosswork_im")
        )
        return {variable: f"postgresql://{user}:{value[secret]}@{settings['PG_ENDPOINT']}/{db}"}, []
    connection = value[purpose + "_pg"]
    if business and settings["PG_MODE"] == "issued" and "worker" in value:
        # The host-side enrollment helper uses loopback. Both Worker containers
        # share the Compose network with the bundled database.
        connection = json.loads((STATE / "secrets/local.json").read_bytes())["business_pg"]
    name = purpose + "-pg.url"
    atomic(files / name, connection["url"].encode(), 0o400, 1000)
    volumes = [f"{files / name}:/run/secrets/{name}:ro"]
    if "ca" in connection:
        ca = purpose + "-pg-ca.pem"
        atomic(files / ca, connection["ca"].encode(), 0o400, 1000)
        volumes.append(f"{files / ca}:/run/secrets/{ca}:ro")
    env = {variable + "_FILE": "/run/secrets/" + name}
    binding = value["binding"] if "binding" in value else fingerprint(value["issuer"])
    # A converted site with a bundled PG has no fingerprint table.
    if binding is not None:
        require(binding, "Missing database binding")
        env["MOSSWORK_OFFLINE_PG_FINGERPRINT"] = binding
    return env, volumes


def render(settings, targets, root, bundle, images, gid, *, check_only=False):
    services = {}
    dynamic = settings.get("DYNAMIC_WORKERS") == "1"
    local = settings.get("LOCAL_CONFIG") == "1"
    for target in targets:
        value = material(settings, target)
        worker = target in settings["WORKERS"]
        role = "worker" if worker else target
        folder = root / target
        folder.mkdir(parents=True, exist_ok=True)
        files = folder / "secrets"
        volumes = []
        env = {}

        def mount(field, name, variable, files=files, value=value, volumes=volumes, env=env):
            atomic(files / name, value[field].encode(), 0o400, 1000)
            path = "/run/secrets/" + name
            volumes.append(f"{files / name}:{path}:ro")
            env[variable] = path

        service = {
            "image": images[{"pg": "pg", "communication": "im", "edge": "edge"}.get(role, "app")][
                "ref"
            ],
            "pull_policy": "never",
            "platform": "linux/amd64",
            "restart": "unless-stopped",
            "ports": [
                f"{port}:{CONTAINER_PORTS.get(target, port)}"
                for _, port in listeners(settings, [target])
            ],
        }
        services[target] = service
        if role in ("control", "web", "worker"):
            app = folder / "app"
            app.mkdir(exist_ok=True)
            os.chown(app, 1000, 1000)
            if role == "web" and not (app / "config.json").exists():
                atomic(app / "config.json", b"{}\n", 0o600, 1000)
            volumes.append(f"{app}:/data/.mosswork" + (":ro" if role == "web" else ""))
            mount("identity", "im_identity", "MOSSWORK_IM_IDENTITY_KEY_FILE")
            business_env, business_volumes = pg_connection(settings, value, files, "business")
            volumes.extend(business_volumes)
            env.update(
                **business_env,
                HOME="/data",
                MOSSWORK_HOME="/data/.mosswork",
                MOSSWORK_DATABASE_POOL_MIN="1",
                MOSSWORK_DATABASE_POOL_MAX="4",
                MOSSWORK_IM_URL="http://"
                + (value["im_endpoint"] if worker else settings["IM_ENDPOINT"]),
                MOSSWORK_COMPANY_RUNTIME_ENABLED="true",
                MOSSWORK_COMPANY_URL=value.get("public_url") or settings["PUBLIC_URL"],
            )
            if dynamic:
                env.update(MOSSWORK_DYNAMIC_WORKERS="1", MOSSWORK_OFFLINE_SITE=settings["SITE_ID"])
            if settings.get("RESOURCE_PROFILE"):
                env["MOSSWORK_RESOURCE_PROFILE"] = settings["RESOURCE_PROFILE"]
            port = "8088"
            service.update(
                user="1000:1000",
                init=True,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
            )
            if worker:
                # The importer reads the original files without access to the
                # Worker token, Docker socket or writable application volume.
                services[f"migration_{target}"] = {
                    "image": service["image"],
                    "pull_policy": "never",
                    "user": "1000:1000",
                    "profiles": ["bootstrap"],
                    "environment": {
                        **business_env,
                        "MOSSWORK_HOME": "/data/.mosswork",
                        "MOSSWORK_NODE_ID": target,
                    },
                    "volumes": [*business_volumes, f"{app}:/data/.mosswork:ro"],
                }
                # Multiple legacy importers can race to create a new project network.
                # Local installs have one Worker and resolve an on-site DB as pg:5432.
                if not local:
                    services[f"migration_{target}"]["network_mode"] = "host"
                entry = normalize_worker(value["worker"], settings.get("RESOURCE_PROFILE") or "4g")
                if "WORKER_OVERRIDES" in settings:
                    from legacy_config import effective_worker

                    entry = effective_worker(settings, target, entry)
                service["container_name"] = f"moss-{settings['SITE_ID']}-{target}"
                env["MOSSWORK_CONTAINER_ID"] = service["container_name"]
                port = str(entry["port"])
                url = value["control"]
                env["MOSSWORK_CONTROL_URL"] = url
                if url.startswith("http:"):
                    env.update(
                        MOSSWORK_CONTROL_HTTP_IP=value["edge"], MOSSWORK_TRUSTED_HTTP_ORIGIN=url
                    )
                else:
                    if "ca" in value:
                        mount("ca", "control-ca.pem", "MOSSWORK_CONTROL_CA_FILE")
                    service["extra_hosts"] = (
                        [urlsplit(url).hostname + ":" + value["edge"]]
                        if urlsplit(url).hostname != value["edge"]
                        else []
                    )
                boot = folder / "incarnation"
                if not boot.exists():
                    atomic(boot, secrets.token_hex(16).encode())
                env.update(
                    MOSSWORK_NODE_ID=target,
                    MOSSWORK_NODE_INCARNATION=boot.read_text(),
                    MOSSWORK_NODE_CAPACITY=str(entry["sandbox_slots"] * entry["tasks_per_sandbox"]),
                    MOSSWORK_NODE_SANDBOX_SLOTS=str(entry["sandbox_slots"]),
                    MOSSWORK_NODE_TASKS_PER_SANDBOX=str(entry["tasks_per_sandbox"]),
                    MOSSWORK_NODE_SANDBOX_MEMORY=str(entry["sandbox_memory"]),
                    MOSSWORK_AGENT_ISOLATION="docker",
                    MOSSWORK_SANDBOX_NETWORK=sandbox_network(settings),
                    MOSSWORK_SANDBOX_IMAGE=images["app"]["ref"],
                    MOSSWORK_SANDBOX_HOST_DATA_DIR=str(app),
                    MOSSWORK_DEVICE_CHANNEL_ENABLED="true",
                )
                if "sandbox_cpus" in entry:
                    env["MOSSWORK_NODE_SANDBOX_NANO_CPUS"] = str(
                        sandbox_limits(entry["sandbox_cpus"])[0]
                    )
                if "sandbox_pids_limit" in entry:
                    env["MOSSWORK_NODE_SANDBOX_PIDS_LIMIT"] = str(entry["sandbox_pids_limit"])
                mount("token", "node.token", "MOSSWORK_NODE_TOKEN_FILE")
                mount("public", "grant.pem", "MOSSWORK_RUNTIME_GRANT_PUBLIC_KEY_FILE")
                volumes.append("/var/run/docker.sock:/var/run/docker.sock")
                service.update(
                    group_add=[gid],
                    restart="no",
                    stop_grace_period="60s",
                    labels={
                        "org.mosswork.node": target,
                        "org.mosswork.incarnation": boot.read_text(),
                    },
                )
            else:
                if role == "web":
                    clients = "/data/.mosswork/desktop-clients"
                    # root is DATA_ROOT for deployment and a scratch directory for check-model.
                    (app / "desktop-clients").mkdir(exist_ok=True)
                    volumes.append(f"{root}/desktop-clients:{clients}:ro")
                    env.update(
                        MOSSWORK_NODE_ID="web@" + settings["WEB_ENDPOINT"],
                        MOSSWORK_ENTERPRISE_RELEASE_SOURCE=clients,
                        MOSSWORK_DESKTOP_UPDATE_SOURCE="local",
                        MOSSWORK_CONTROL_URL="http://" + settings["CONTROL_ENDPOINT"],
                    )
                    if not dynamic:
                        first = next(iter(settings["WORKERS"].values()))
                        env["MOSSWORK_WORKER_URL"] = f"http://{first['ip']}:{first['port']}"
                else:
                    mount("key", "grant.pem", "MOSSWORK_RUNTIME_GRANT_PRIVATE_KEY_FILE")
                    if dynamic:
                        env["MOSSWORK_WORKER_JOIN_URL"] = settings["CONTROL_URL"]
                    if not local:
                        registry = folder / "registry"
                        atomic(registry / "nodes.json", encode(value["registry"]), 0o400, 1000)
                        registry.chmod(0o711)
                        volumes.append(f"{registry}:/run/registry:ro")
                        env["MOSSWORK_NODE_REGISTRY_FILE"] = "/run/registry/nodes.json"
            service["command"] = [
                "mosswork",
                "run",
                "--role",
                role,
                "--host",
                "0.0.0.0",
                "--port",
                port,
            ]
            service["healthcheck"] = health(f"http://127.0.0.1:{port}")
            if role == "control":
                init_env = {
                    **env,
                    "MOSSWORK_CONTROL_URL": "http://" + settings["CONTROL_ENDPOINT"],
                    "MOSSWORK_WORKER_URLS": json.dumps(
                        {
                            name: f"http://{entry['ip']}:{entry['port']}"
                            for name, entry in settings["WORKERS"].items()
                        }
                    ),
                    # Preserve workspace routing, but count only credentials accepted by Control.
                    "MOSSWORK_REVOKED_WORKERS": json.dumps(
                        sorted(settings["WORKERS"].keys() - value["registry"].keys())
                    ),
                    "MOSSWORK_WORKER_RESOURCES": json.dumps(
                        {
                            name: {
                                key: entry[key]
                                for key in (
                                    "sandbox_slots",
                                    "tasks_per_sandbox",
                                    "sandbox_memory",
                                    "sandbox_cpus",
                                    "sandbox_pids_limit",
                                )
                                if key in entry
                            }
                            for name, entry in settings["WORKERS"].items()
                            if name in value["registry"]
                        },
                        separators=(",", ":"),
                    ),
                    "MOSSWORK_OFFLINE_SITE": settings["SITE_ID"],
                }
                services["initialize"] = {
                    "image": service["image"],
                    "pull_policy": "never",
                    "user": "1000:1000",
                    "environment": init_env,
                    "volumes": [
                        *business_volumes,
                        str(app) + ":/data/.mosswork",
                        f"{bundle}/compose/initialize.py:/initialize.py:ro",
                        f"{bundle}/compose/restore_monolith.py:/restore_monolith.py:ro",
                    ],
                    "command": ["python", "/initialize.py"],
                    "profiles": ["bootstrap"],
                }
                if local:
                    atomic(files / "admin", value["admin"].encode(), 0o400, 1000)
                    services["initialize"]["volumes"].append(f"{files}/admin:/run/secrets/admin:ro")
                    init_env["MOSSWORK_ADMIN_PASSWORD_FILE"] = "/run/secrets/admin"
                else:
                    init_env["MOSSWORK_ADMIN_PASSWORD"] = value["admin"]
                im_env, im_volumes = pg_connection(settings, value, files, "communication")
                services["pg-preflight"] = {
                    "image": service["image"],
                    "pull_policy": "never",
                    "user": "1000:1000",
                    "environment": {
                        **business_env,
                        **im_env,
                        **({"MOSSWORK_OFFLINE_SITE": settings["SITE_ID"]} if local else {}),
                    },
                    "volumes": [
                        *business_volumes,
                        *im_volumes,
                        f"{bundle}/compose/check_customer_pg.py:/check_customer_pg.py:ro",
                    ],
                    "command": ["python", "/check_customer_pg.py", "--check"],
                    "profiles": ["bootstrap"],
                }
                services["im-migrate"] = {
                    "image": images["im"]["ref"],
                    "pull_policy": "never",
                    "environment": {
                        **im_env,
                        "MOSSWORK_IM_IDENTITY_KEY_FILE": "/run/migration-key",
                        "MOSSWORK_IM_CURSOR_KEY_FILE": "/run/migration-key",
                    },
                    "volumes": [*im_volumes, f"{files}/im_identity:/run/migration-key:ro"],
                    "command": ["--migrate"],
                    "profiles": ["bootstrap"],
                }
                if not check_only:
                    atomic(STATE / "initial-admin", ("admin\n" + value["admin"] + "\n").encode())
        elif role == "pg":
            pgdata = folder / "data"
            pgdata.mkdir(exist_ok=True)
            service.update(
                healthcheck={
                    "test": [
                        "CMD-SHELL",
                        "PGPASSWORD=$$MOSSWORK_APP_PASSWORD psql -X -w -h pg -U mosswork_app -d mosswork -Atqc 'SELECT 1' >/dev/null && "
                        "PGPASSWORD=$$IM_APP_PASSWORD psql -X -w -h pg -U im_app -d mosswork_im -Atqc 'SELECT 1' >/dev/null",
                    ],
                    "interval": "3s",
                    "timeout": "3s",
                    "retries": 40,
                },
            )
            env["POSTGRES_USER"] = "mosswork_bootstrap"
            if local:
                env.update(MOSSWORK_OFFLINE_SITE=settings["SITE_ID"], PGSSLMODE="disable")
                for field, prefix in (("business_init", "DB"), ("communication_init", "IM_DB")):
                    item = value[field]
                    env[prefix + "_USER"] = item["user"]
                    env[prefix + "_NAME"] = item["database"]
                    name = prefix.lower() + "-password"
                    atomic(files / name, item["password"].encode(), 0o400, 999)
                    volumes.append(f"{files / name}:/run/secrets/{name}:ro")
                    env[prefix + "_PASSWORD_FILE"] = "/run/secrets/" + name
                atomic(files / "bootstrap", value["pg"].encode(), 0o400, 999)
                volumes.append(f"{files}/bootstrap:/run/secrets/bootstrap:ro")
                env["POSTGRES_PASSWORD_FILE"] = "/run/secrets/bootstrap"
                service["healthcheck"]["test"] = [
                    "CMD-SHELL",
                    " && ".join(
                        f'PGPASSWORD="$$(cat "$${prefix}_PASSWORD_FILE")" psql -X -w -h pg -U "$${prefix}_USER" -d "$${prefix}_NAME" -Atqc \'SELECT 1\' >/dev/null'
                        for prefix in ("DB", "IM_DB")
                    ),
                ]
            else:
                env.update(
                    POSTGRES_PASSWORD=value["pg"],
                    MOSSWORK_APP_PASSWORD=value["db"],
                    IM_APP_PASSWORD=value["im_db"],
                )
            volumes += [
                f"{pgdata}:/var/lib/postgresql/data",
                f"{bundle}/compose/init-databases.sh:/docker-entrypoint-initdb.d/10-databases.sh:ro",
            ]
        elif role == "communication":
            media = folder / "media"
            media.mkdir(exist_ok=True)
            os.chown(media, 1000, 1000)
            volumes.append(f"{media}:/data/media")
            mount("identity", "identity", "MOSSWORK_IM_IDENTITY_KEY_FILE")
            mount("cursor", "cursor", "MOSSWORK_IM_CURSOR_KEY_FILE")
            im_env, im_volumes = pg_connection(settings, value, files, "communication")
            volumes.extend(im_volumes)
            if local and "control" not in settings["ROLES"].split(","):
                services["im-ready"] = {
                    "image": images["app"]["ref"],
                    "pull_policy": "never",
                    "profiles": ["bootstrap"],
                    "user": "1000:1000",
                    "environment": im_env,
                    "volumes": [
                        *im_volumes,
                        f"{bundle}/compose/initialize.py:/initialize.py:ro",
                        f"{bundle}/compose/im-migrations.json:/im-migrations.json:ro",
                    ],
                    "command": ["python", "/initialize.py", "--wait-im"],
                }
            env.update(
                **im_env,
                MOSSWORK_IM_MEDIA_ROOT="/data/media",
            )
            service["healthcheck"] = health_command(
                ["CMD", "/usr/local/bin/im-server", "--healthcheck"]
            )
        else:
            proxy(settings, folder)
            address = settings["PUBLIC_URL"].rstrip("/")
            public = urlsplit(address)
            port = public.port or (443 if public.scheme == "https" else 80)
            ca = "--cacert /tls/public-cert.pem " if public.scheme == "https" else ""
            service["healthcheck"] = health_command(
                [
                    "CMD-SHELL",
                    "nginx -t && curl --noproxy '*' --fail --silent --show-error --max-time 3 "
                    + ca
                    + f"--resolve {public.hostname}:{port}:127.0.0.1 "
                    + f"{address}/api/health/ready"
                    + """ | grep -Fq '"web":true'""",
                ]
            )
            service.update(entrypoint=["nginx"], command=["-g", "daemon off;"])
            volumes.append(f"{folder}/nginx:/etc/nginx/conf.d:ro")
            if settings.get("WEB_DISCOVERY") == "auto":
                mount("edge_key", "edge_key", "EDGE_KEY_FILE")
                env["EDGE_CONTROL"] = settings["CONTROL_ENDPOINT"]
                reserved = [settings["CONTROL_ENDPOINT"], settings.get("IM_ENDPOINT", "")]
                for key in ("PUBLIC_URL", "CONTROL_URL"):
                    origin = urlsplit(settings[key])
                    reserved.append(
                        f"{origin.hostname}:{origin.port or (443 if origin.scheme == 'https' else 80)}"
                    )
                env["EDGE_RESERVED"] = ",".join(reserved)
                volumes += [
                    f"{bundle}/compose/edge-sync:/usr/local/bin/edge-sync:ro",
                    f"{folder}/discovery:/run/moss-edge",
                ]
                service["healthcheck"] = health_command(
                    ["CMD-SHELL", "/usr/local/bin/edge-sync && nginx -t"]
                )
            tls = STATE / "tls"
            if tls.exists():
                volumes.append(f"{os.environ['HOST_SITE']}/tls:/tls:ro")
        service.update(environment=env, volumes=volumes)
    return {"services": services}
