"""Read one host's offline configuration inside the short-lived app container."""

import ipaddress
import json
import os
import re
import secrets
import stat
import sys
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from checks import listeners
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from customer_pg import connection
from provisioning import (
    DEFAULT_SANDBOX_SLOTS,
    NODE,
    ROLES,
    STATE,
    atomic,
    check_edge_tls,
    config,
    encode,
    endpoint,
    fingerprint,
    memory_bytes,
    new_private_key,
    normalize_worker,
    private_ip,
    require,
    sandbox_network,
    site_origin,
    validate_data_root,
    web_endpoints,
    worker_ca,
)

from octop.infra.execution.role_credentials import edge_key, open_role, role_digest

FIELDS = {
    "SITE_ID",
    "ROLES",
    "APP_IP",
    "PUBLIC_PORT",
    "CONTROL_PORT",
    "PG_PORT",
    "PUBLIC_URL",
    "WORKER_JOIN_URL",
    "CONTROL_ENDPOINT",
    "WEB_ENDPOINT",
    "WEB_ENDPOINTS",
    "WEB_DISCOVERY",
    "IM_ENDPOINT",
    "WORKER_ID",
    "WORKER_IP",
    "WORKER_PORT",
    "SANDBOX_SLOTS",
    "TASKS_PER_SANDBOX",
    "SANDBOX_MEMORY",
    "SANDBOX_CPUS",
    "SANDBOX_PIDS_LIMIT",
    "MOSSWORK_SANDBOX_NETWORK",
    *(
        prefix + field
        for prefix in ("DB_", "IM_DB_")
        for field in ("HOST", "PORT", "NAME", "USER", "PASSWORD")
    ),
}


def read_fields(path):
    require(
        path.is_file() and not path.is_symlink() and stat.S_IMODE(path.stat().st_mode) == 0o600,
        "请先执行 chmod 600 config/site.env 并核对文件。",
    )
    fields = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        require(
            sep and re.fullmatch("[A-Z][A-Z0-9_]*", key),
            f"config/site.env 第 {number} 行需要 KEY=VALUE",
        )
        require(key not in fields, f"config/site.env 第 {number} 行重复设置 {key}")
        require(key in FIELDS, f"config/site.env 第 {number} 行新站未知配置项 {key}")
        if value.lstrip().startswith(("'", '"')):
            match = re.fullmatch(r"""\s*(['"])(.*?)\1(?:\s+#.*)?""", value)
            require(match, f"config/site.env 第 {number} 行请检查 {key} 引号")
            value = match[2]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        placeholder = (
            value.strip().lower() in {"<业务库密码>", "<通信库密码>", "<密码>", "<password>"}
            if key in {"DB_PASSWORD", "IM_DB_PASSWORD"}
            else value.startswith("<")
        )
        require(
            not placeholder and "\0" not in value, f"config/site.env 第 {number} 行请替换 {key}"
        )
        fields[key] = value
    return {k: v for k, v in fields.items() if v}


def expand_roles(value):
    aliases = {"app": ROLES[1:], "all-in-one": (*ROLES, "worker")}
    selected = set()
    for role in value.split(","):
        selected.update(aliases.get(role.strip(), (role.strip(),)))
    allowed = (*ROLES, "worker")
    require(
        selected and selected <= set(allowed), "ROLES 只能设置 app、all-in-one 或有效的本机角色"
    )
    return [role for role in allowed if role in selected]


def required(fields, key):
    require(fields.get(key), f"请在 config/site.env 中填写 {key}")
    return fields[key]


def port(value, key):
    require(value.isdecimal() and 0 < int(value) < 65536, f"请检查 {key} 端口")
    return int(value)


def addresses(fields, roles):
    result = {}
    app = private_ip(fields["APP_IP"]) if "APP_IP" in fields else None
    if "WEB_DISCOVERY" in fields:
        require(
            "edge" in roles and fields["WEB_DISCOVERY"] == "auto",
            "仅 Edge 可配置 WEB_DISCOVERY=auto",
        )
        require("WEB_ENDPOINTS" not in fields, "WEB_DISCOVERY 与 WEB_ENDPOINTS 不能同时设置")
        require(
            "web" in roles or "WEB_ENDPOINT" not in fields,
            "独立 Edge 的 WEB_DISCOVERY 与 WEB_ENDPOINT 不能同时设置",
        )
        result["WEB_DISCOVERY"] = "auto"
    if (
        "edge" in roles
        and "web" not in roles
        and not ({"WEB_ENDPOINT", "WEB_ENDPOINTS"} & fields.keys())
    ):
        result["WEB_DISCOVERY"] = "auto"
    if "WEB_ENDPOINTS" in fields:
        require("edge" in roles, "WEB_ENDPOINTS 仅用于 Edge 所在主机")
        result["WEB_ENDPOINTS"] = fields["WEB_ENDPOINTS"]
    for key, owner, clients, default in (
        ("CONTROL_ENDPOINT", "control", {"web", "edge"}, 18081),
        ("WEB_ENDPOINT", "web", {"edge"}, 18080),
        ("IM_ENDPOINT", "communication", {"control", "web"}, 8090),
    ):
        if owner not in roles and not clients.intersection(roles):
            continue
        if (
            key == "WEB_ENDPOINT"
            and "web" not in roles
            and ("WEB_ENDPOINTS" in fields or "WEB_DISCOVERY" in result)
        ):
            continue
        if owner in roles and app:
            result[key] = endpoint(fields.get(key, f"{app}:{default}"))
            require(result[key].split(":")[0] == app, f"{key} 与 APP_IP 冲突")
        else:
            result[key] = endpoint(required(fields, key))
    require(len(result) == len(set(result.values())), "站内服务地址重复，请核对 *_ENDPOINT")
    for key, shortcut, needed, scheme, default in (
        ("PUBLIC_URL", "PUBLIC_PORT", {"control", "web", "edge"}, "http", "19180"),
        ("WORKER_JOIN_URL", "CONTROL_PORT", {"control", "edge", "worker"}, "https", "19181"),
    ):
        if not needed.intersection(roles):
            continue
        value = fields.get(key)
        if "edge" not in roles:
            value = required(fields, key)
        if not value:
            require(app, f"请填写 {key} 或 APP_IP")
            value = f"{scheme}://{app}:{port(fields.get(shortcut, default), shortcut)}"
        origin = urlsplit(value)
        host = origin.hostname
        require(host, f"请检查 {key}")
        result[key] = site_origin(value, key, host)
        if "edge" in roles and shortcut in fields:
            require(
                port(fields[shortcut], shortcut)
                == (origin.port or (443 if origin.scheme == "https" else 80)),
                f"{key} 与 {shortcut} 冲突",
            )
        if app and "edge" in roles and re.fullmatch(r"[0-9.]+", host):
            require(host == app, f"{key} 与 APP_IP 冲突")
        if key == "WORKER_JOIN_URL":
            if origin.scheme == "http":
                private_ip(host)
            result.update(CONTROL_URL=result[key], EDGE_IP=host)
    if "PUBLIC_URL" in result and "CONTROL_URL" in result:
        require(result["PUBLIC_URL"] != result["CONTROL_URL"], "PUBLIC_URL 与 WORKER_JOIN_URL 冲突")
    if "WEB_ENDPOINTS" in result:
        result["WEB_ENDPOINTS"] = ",".join(web_endpoints(result))
    return result


def databases(fields, roles):
    local = "pg" in roles
    result, targets = {}, {}
    if local:
        result["pg_port"] = port(fields.get("PG_PORT", "19182"), "PG_PORT")
    for purpose, prefix, consumers in (
        ("business", "DB_", {"control", "web", "worker", "pg"}),
        ("communication", "IM_DB_", {"control", "communication", "pg"}),
    ):
        if not consumers.intersection(roles):
            continue
        # All role containers use the Compose bridge and publish their host port.
        host = fields.get(prefix + "HOST")
        if local:
            require(not host or host == fields.get("APP_IP"), f"{prefix}HOST 与本机 pg 冲突")
            require(
                prefix + "PORT" not in fields or fields[prefix + "PORT"] == str(result["pg_port"]),
                f"{prefix}PORT 与 PG_PORT 冲突",
            )
            host, number = "pg", 5432
        else:
            host = required(fields, prefix + "HOST")
            number = port(required(fields, prefix + "PORT"), prefix + "PORT")
        entry = {"host": host, "port": number, "sslmode": "disable"}
        for field, suffix in (("database", "NAME"), ("user", "USER"), ("password", "PASSWORD")):
            entry[field] = required(fields, prefix + suffix)
        if local:
            for field in ("database", "user"):
                require(
                    re.fullmatch("[a-z_][a-z0-9_]{0,62}", entry[field])
                    and entry[field]
                    not in ("postgres", "template0", "template1", "mosswork_bootstrap"),
                    f"请检查 {prefix}NAME 和 {prefix}USER",
                )
            result[purpose + "_init"] = entry
        targets[purpose], result[purpose + "_pg"] = connection(entry, purpose, STATE, local=True)
        if local and purpose == "business" and "worker" in roles:
            _, result["worker_pg"] = connection(
                dict(entry, host="127.0.0.1", port=result["pg_port"]), purpose, STATE, local=True
            )
    if len(targets) == 2:
        require(targets["business"] != targets["communication"], "业务库和通信库不能相同")
        if local:
            require(fields["DB_USER"] != fields["IM_DB_USER"], "内置数据库需使用两个不同账号")
            require(
                fields["DB_PASSWORD"] != fields["IM_DB_PASSWORD"], "内置数据库需使用两个不同密码"
            )
    result["targets"] = targets
    return result


def worker(fields):
    name = required(fields, "WORKER_ID")
    require(
        NODE.fullmatch(name)
        and name not in (*ROLES, "pg-preflight", "initialize", "im-migrate", "im-ready"),
        "请检查 WORKER_ID",
    )
    item = normalize_worker(
        {
            "id": name,
            "ip": private_ip(fields.get("WORKER_IP") or required(fields, "APP_IP")),
            "port": port(fields.get("WORKER_PORT", "19186"), "WORKER_PORT"),
            "sandbox_slots": int(fields.get("SANDBOX_SLOTS", DEFAULT_SANDBOX_SLOTS)),
            "tasks_per_sandbox": int(fields.get("TASKS_PER_SANDBOX", "1")),
            "sandbox_memory": fields.get("SANDBOX_MEMORY", "256m"),
            "sandbox_cpus": float(fields.get("SANDBOX_CPUS", "1")),
            "sandbox_pids_limit": int(fields.get("SANDBOX_PIDS_LIMIT", "128")),
        }
    )
    require(
        item["sandbox_slots"] * memory_bytes(item["sandbox_memory"]) <= 1024**5,
        "请检查 SANDBOX_SLOTS 和 SANDBOX_MEMORY",
    )
    return item


def ensure_tls(site, settings, roles, existing, issued):
    if "edge" not in roles:
        return
    tls = site / "tls"
    control = urlsplit(settings["CONTROL_URL"])
    parts = [tls / name for name in ("control-ca.pem", "control-cert.pem", "control-key.pem")]
    auto = not existing and "control" in roles
    if issued and not all(
        path.is_file()
        and not path.is_symlink()
        and fingerprint(path.read_text()) == issued.get(path.name)
        for path in parts
    ):
        issued = None
    replace_draft = issued and auto and issued["host"] != control.hostname
    if control.scheme == "https" and (replace_draft or not (tls / "control-cert.pem").exists()):
        require(
            replace_draft
            or (auto and not any(path.exists() or path.is_symlink() for path in parts)),
            "请在 Edge 机准备 tls/control-cert.pem 和 tls/control-key.pem",
        )
        host = control.hostname
        try:
            san = x509.IPAddress(ipaddress.ip_address(host))
        except ValueError:
            san = x509.DNSName(host)
        now = datetime.now(UTC)
        issuer = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "mosswork local CA")])
        signer = ec.generate_private_key(ec.SECP256R1())
        key = ec.generate_private_key(ec.SECP256R1())
        for ca, private, name in (
            (True, signer, "control-ca.pem"),
            (False, key, "control-cert.pem"),
        ):
            cert = (
                x509.CertificateBuilder()
                .subject_name(
                    issuer
                    if ca
                    else x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, host[:64])])
                )
                .issuer_name(issuer)
                .public_key(private.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=3650))
                .add_extension(
                    x509.BasicConstraints(ca=ca, path_length=0 if ca else None), critical=True
                )
                .add_extension(x509.SubjectAlternativeName([san]), critical=False)
                .add_extension(
                    x509.SubjectKeyIdentifier.from_public_key(private.public_key()), critical=False
                )
                .add_extension(
                    x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()),
                    critical=False,
                )
                .add_extension(
                    x509.KeyUsage(True, False, False, False, False, ca, ca, False, False),
                    critical=True,
                )
                .sign(signer, hashes.SHA256())
            )
            atomic(tls / name, cert.public_bytes(serialization.Encoding.PEM))
        atomic(
            tls / "control-key.pem",
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
        issued = {"host": host, **{path.name: fingerprint(path.read_text()) for path in parts}}
    check_edge_tls(settings)
    return issued


class JoinRequired(ValueError):
    def __init__(self, role):
        self.role = role
        self.start_pg = False
        super().__init__(f"请向 Control 申请 {role} 加入码")


def claim_material(fields, role, code):
    import httpx
    from cryptography.fernet import InvalidToken

    require(
        fields.get("CONTROL_ENDPOINT"), "请设置 CONTROL_ENDPOINT 领取身份或准备 secrets/im-identity"
    )
    address = endpoint(fields["CONTROL_ENDPOINT"])
    if not code:
        raise JoinRequired(role)
    try:
        site = fields["SITE_ID"]
        with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
            result = client.post(
                f"http://{address}/_cluster/roles/join",
                json={"site": site, "role": role, "digest": role_digest(code)},
            )
            result.raise_for_status()
            return open_role(code, site, role, result.json()["sealed"])
    except (httpx.HTTPError, InvalidToken, KeyError, TypeError, ValueError):
        raise ValueError(
            "领取身份失败，请核对站点、Control 地址和角色，必要时重新申请加入码"
        ) from None


def prepare(site, host, code=""):
    env = site / ".env"
    require(
        not any((site / item).exists() for item in ("authority.json", "site.env", ".site-dir"))
        and not (site / "current").is_symlink()
        and not env.is_symlink()
        and (not env.exists() or "LOCAL_CONFIG=1" in env.read_text().splitlines()),
        "检测到原安装目录，请使用新版包在独立目录执行 sudo ./upgrade.sh --site",
    )
    fields = read_fields(site / "config/site.env")
    validate_data_root(f"{host}/data")
    roles = expand_roles(required(fields, "ROLES"))
    project = required(fields, "SITE_ID")
    require(NODE.fullmatch(project), "请检查 SITE_ID")
    settings = {
        "SITE_ID": project,
        "ROLES": ",".join(roles),
        "DATA_ROOT": f"{host}/data",
        "LOCAL_CONFIG": "1",
        "DYNAMIC_WORKERS": "1",
        "PG_MODE": "issued" if "pg" in roles else "customer",
        **addresses(fields, roles),
    }
    db = databases(fields, roles)
    if "pg" in roles:
        settings["PG_ENDPOINT"] = f"pg:{db['pg_port']}"
    if "worker" in roles and "control" not in roles:
        required(fields, "WORKER_IP")
    workers = [worker(fields)] if "worker" in roles else []
    if workers:
        settings["MOSSWORK_SANDBOX_NETWORK"] = sandbox_network(fields)
    settings["WORKER_ID"] = workers[0]["id"] if workers else ""
    settings.setdefault("WORKER_JOIN_URL", "")
    settings["WORKERS"] = {item["id"]: item for item in workers}
    targets = [role if role != "worker" else settings["WORKER_ID"] for role in roles]
    assigned = {}
    for target, number in listeners(settings, targets):
        require(
            number not in assigned, f"本机 {target} 与 {assigned.get(number)} 的端口 {number} 冲突"
        )
        assigned[number] = target
    store = site / "secrets/local.json"
    live = os.environ.get("LIVE_WORKER") == "1"
    if live:
        previous = config(env)
        require(
            previous["WORKERS"] == settings["WORKERS"]
            and sandbox_network(previous) == sandbox_network(settings)
            and previous["CONTROL_URL"] == settings.get("CONTROL_URL"),
            "修改运行中的 Worker 前请先执行 sudo ./stop.sh --role worker",
        )
    # A validated draft may exist after a failed preflight. Rendering a role
    # or attempting enrollment is the point where the identity becomes fixed.
    prior = live or any(
        (site / name).exists()
        for name in (
            "installed.json",
            "pending-render.json",
            "storage.json",
            ".installed",
            ".upgrade-state",
            "docker-compose.yml",
            "compose.json",
            "data/.moss-site",
            "data/pg/data/PG_VERSION",
            "secrets/worker-pending.json",
            "secrets/worker.json",
        )
    )
    require(not prior or store.is_file(), "缺少本机身份记录，请恢复原 secrets/local.json")
    identity = {
        "site": project,
        "roles": roles,
        "node": settings["WORKER_ID"],
        "data": settings["DATA_ROOT"],
    }
    saved = json.loads(store.read_bytes()) if store.exists() else {}
    issued = saved.get("auto_tls")
    if prior:
        require(
            saved["identity_record"] == identity,
            "禁止通过配置更换站点、角色、目录或 Worker ID，请恢复原配置",
        )
        require(
            saved["targets"] == db["targets"] and saved.get("pg_port") == db.get("pg_port"),
            "数据库目标变更需要迁移，请恢复原配置",
        )
        if "pg" in roles:
            for purpose, prefix in (("business_init", "DB_"), ("communication_init", "IM_DB_")):
                require(
                    all(saved[purpose][k] == db[purpose][k] for k in ("user", "password")),
                    f"内置数据库已初始化，请恢复原 {prefix}USER 和 {prefix}PASSWORD",
                )
    elif saved.get("identity_record") != identity:
        saved = {
            "identity_record": identity,
            "volume_id": saved.get("volume_id") or secrets.token_hex(32),
        }
        if "pg" in roles:
            saved["pg"] = secrets.token_hex(32)
        if "control" in roles:
            saved.update(key=new_private_key(), admin=secrets.token_hex(32))
        if "communication" in roles:
            saved["cursor"] = secrets.token_hex(32)
    saved.update(db)
    saved["binding"] = fingerprint("mosswork:" + project)
    pin = site / "site.fingerprint"
    require(not prior or pin.is_file(), "缺少原站点指纹，请恢复备份")
    require(not pin.exists() or pin.read_text().strip() == saved["volume_id"], "原站点指纹不匹配")
    # The remote Control needs this database before it can issue the first code.
    pending = saved.get("pending_role")
    if pending:
        for name in ("installed.json", "pending-render.json"):
            path = site / name
            require(
                not path.exists() or json.loads(path.read_bytes()) == ["pg"],
                "请核对首次启动的 PG 记录和原有身份",
            )
    try:
        prepare_identity(site, fields, settings, roles, prior, saved, code)
    except JoinRequired as exc:
        if "pg" in roles and (not prior or pending == exc.role):
            saved["pending_role"] = exc.role
            save_local(site, settings, workers, saved)
            exc.start_pg = True
        raise
    saved.pop("pending_role", None)
    issued = ensure_tls(site, settings, roles, prior, issued)
    if issued:
        saved["auto_tls"] = issued
    else:
        saved.pop("auto_tls", None)
    save_local(site, settings, workers, saved)


def prepare_identity(site, fields, settings, roles, prior, saved, code):
    fixed = {"control", "web", "communication"}
    if fixed.intersection(roles):
        material = site / "secrets/im-identity"
        require(not material.is_symlink(), "通信身份文件不能使用软链接")
        if not material.exists():
            role = "communication" if "communication" in roles else "web"
            require(
                "identity" not in saved and (not prior or saved.get("pending_role") == role),
                "请恢复原 secrets/im-identity",
            )
            if "control" in roles:
                value = secrets.token_hex(32)
            else:
                value = claim_material(fields, role, code)
            atomic(material, value.encode())
        require(
            not material.is_symlink() and not stat.S_IMODE(material.stat().st_mode) & 0o077,
            "请限制 secrets/im-identity 权限为 0600",
        )
        value = material.read_text().strip()
        require(
            len(value) >= 32 and saved.get("identity", value) == value,
            "通信身份无效或已变更，请核对 secrets/im-identity",
        )
        saved["identity"] = value
    if settings.get("WEB_DISCOVERY") and "identity" not in saved and not saved.get("edge_key"):
        saved["edge_key"] = claim_material(fields, "edge", code)


def save_local(site, settings, workers, saved):
    atomic(site / "secrets/local.json", encode(saved))
    atomic(site / "site.fingerprint", (saved["volume_id"] + "\n").encode())
    settings["WORKERS"] = "'" + encode(workers).decode() + "'"
    atomic(site / ".env", "".join(f"{key}={value}\n" for key, value in settings.items()).encode())


def local_material(site, settings, target):
    data = json.loads((site / "secrets/local.json").read_bytes())
    record = data["identity_record"]
    require(
        record["site"] == settings["SITE_ID"]
        and data["volume_id"] == (site / "site.fingerprint").read_text().strip(),
        "站点身份不匹配",
    )
    is_worker = target in settings["WORKERS"]
    require(("worker" if is_worker else target) in record["roles"], "角色不属于本机")
    result = {"site": record["site"], "target": target, "binding": data["binding"]}
    if target == "pg":
        result.update({key: data[key] for key in ("pg", "business_init", "communication_init")})
    if target in ("control", "web") or is_worker:
        result["business_pg"] = (
            data["worker_pg"] if is_worker and "worker_pg" in data else data["business_pg"]
        )
    if target in ("control", "communication"):
        result["communication_pg"] = data["communication_pg"]
    if target in ("control", "web", "communication"):
        result["identity"] = data["identity"]
    if target == "edge" and settings.get("WEB_DISCOVERY"):
        result["edge_key"] = data.get("edge_key") or edge_key(settings["SITE_ID"], data["identity"])
    if target == "control":
        result.update(key=data["key"], admin=data["admin"], registry={})
    if target == "communication":
        result["cursor"] = data["cursor"]
    if is_worker:
        path = site / "secrets/worker.json"
        require(path.is_file() and not path.is_symlink(), "请先完成 Worker 登记")
        joined = json.loads(path.read_bytes())
        # Enrollment verifies the original database binding of an upgraded site.
        result["binding"] = joined.get("business_binding", data["binding"])
        result.update(
            {
                key: joined[key]
                for key in ("token", "identity", "public", "im_endpoint", "public_url")
            }
        )
        result.update(
            worker=settings["WORKERS"][target],
            control=settings["CONTROL_URL"],
            edge=settings["EDGE_IP"],
        )
        if ca := worker_ca(settings):
            result["ca"] = ca
    return result


if __name__ == "__main__":
    try:
        prepare(
            STATE,
            os.environ["HOST_SITE"],
            sys.stdin.readline().strip() if "--join" in sys.argv else "",
        )
    except JoinRequired as exc:
        status = {"web": 41, "communication": 42, "edge": 43}[exc.role]
        raise SystemExit(status + (10 if exc.start_pg else 0)) from None
    except (KeyError, ValueError, OSError) as exc:
        raise SystemExit(f"请核对本机 config/site.env 和身份文件。{exc}") from None
