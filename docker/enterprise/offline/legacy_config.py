"""Apply local Worker quotas without modifying issued enrollment archives."""

import http.client
import json
import os
import re
import sys
import tarfile
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from lifecycle_package import ordered_roles
from provisioning import (
    DEFAULT_SANDBOX_SLOTS,
    STATE,
    atomic,
    config,
    encode,
    material,
    normalize_worker,
    sandbox_network,
    web_endpoints,
)
from upgrade_host import legacy_config
from worker_join import EnrollmentError, exchange, require

from octop import __version__

OPERATOR = Path("/operator/site.env")
QUOTAS = {
    "sandbox_slots": int,
    "tasks_per_sandbox": int,
    "sandbox_memory": str,
    "sandbox_cpus": float,
    "sandbox_pids_limit": int,
}


def fields(data):
    # upgrade_host emits literal values, including quotes, spaces, '=' and '#' in passwords.
    result = {}
    for raw in data.decode().split("\n"):
        line = raw.removesuffix("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        require(sep and re.fullmatch(r"[A-Z][A-Z0-9_]*", key), "config/site.env 格式错误")
        require(key not in result, f"config/site.env 重复字段 {key}")
        result[key] = value
    return result


def quotas(worker):
    values = {"sandbox_cpus": 1, "sandbox_pids_limit": 128, **worker}
    return {name: values[name] for name in QUOTAS}


def effective_worker(settings, node, entry):
    """Apply only resource fields after provisioning.material has verified the signed entry."""
    overrides = json.loads(settings.get("WORKER_OVERRIDES", "{}"))
    require(
        isinstance(overrides, dict)
        and overrides.keys() <= settings["WORKERS"].keys()
        and all(
            isinstance(item, dict) and item.keys() == QUOTAS.keys() for item in overrides.values()
        ),
        "Worker 配额记录无效",
    )
    if not overrides:
        return entry
    require(
        settings.get("DYNAMIC_WORKERS") == "1" and settings.get("LOCAL_CONFIG") != "1",
        "仅升级后的签发站点可调整原节点配额",
    )
    return normalize_worker({**entry, **overrides.get(node, {})})


def desired_quotas(settings, targets, materials, operator):
    expected = fields(legacy_config(settings, targets, list(materials.values())))
    actual = fields(operator.read_bytes())
    expected.pop("MOSSWORK_SANDBOX_NETWORK", None)
    sandbox_network(actual)
    actual.pop("MOSSWORK_SANDBOX_NETWORK", None)
    if "edge" in targets and "WEB_ENDPOINTS" in actual:
        web_endpoints({**settings, "WEB_ENDPOINTS": actual.pop("WEB_ENDPOINTS")})
    workers = settings["WORKERS"]
    nodes = [name for name in targets if name in workers]
    desired = {}
    for index, node in enumerate(nodes, 1):
        prefix = f"WORKER_{index}_" if len(nodes) > 1 else ""
        values = quotas(workers[node])
        for name, parse in QUOTAS.items():
            key = prefix + name.upper()
            if name == "sandbox_slots" and not actual.get(key):
                actual[key] = DEFAULT_SANDBOX_SLOTS
            require(key not in expected or key in actual, f"config/site.env 缺少字段 {key}")
            expected.pop(key, None)
            if key in actual:
                try:
                    values[name] = parse(actual.pop(key))
                except ValueError as exc:
                    raise EnrollmentError(f"请检查 config/site.env 中的 {key}") from exc
        try:
            desired[node] = quotas(normalize_worker({**workers[node], **values}))
        except ValueError as exc:
            raise EnrollmentError(f"请检查 config/site.env 中 {node} 的沙箱配额") from exc
    for key in actual.keys() - expected.keys():
        raise EnrollmentError(f"config/site.env 未知字段 {key}")
    for key, value in expected.items():
        require(actual.get(key) == value, f"已签发配置 {key} 不能修改或删除，请恢复原值")
    return desired


def configure(grant, resources):
    worker = grant["worker"]
    body = {
        "node": grant["target"],
        "site": grant["site"],
        "version": __version__,
        "origin": f"http://{worker['ip']}:{worker['port']}",
        "resources": resources,
    }
    # A Worker-only host can have its private CA exclusively in its signed archive.
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        if "ca" in grant:
            atomic(root / "tls/control-ca.pem", grant["ca"].encode())
        result = exchange(root, grant["control"], grant["token"], body, "configure")
    require(
        result["site"] == body["site"] and result["node"] == body["node"],
        "Worker 配额登记返回身份不匹配",
    )


def apply(site, operator, live, *, validate_only=False):
    runtime = site / ".runtime"
    issued = runtime / "issued.env"
    effective = runtime / ".env"
    pending = runtime / "worker-config-pending.json"
    source = issued
    if not issued.exists():
        require(not effective.exists() and not pending.exists(), "请恢复原始签发配置")
        source = site / ".env" if (site / ".env").is_file() else site / "site.env"
    settings = config(source)
    require(
        settings.get("DYNAMIC_WORKERS") == "1"
        and settings.get("LOCAL_CONFIG") != "1"
        and "WORKER_OVERRIDES" not in settings,
        "请恢复原始签发配置",
    )
    # Reproduce the conversion order even if roles were installed incrementally.
    targets = ordered_roles(site / "installed.json", source)
    materials = {target: material(settings, target) for target in targets}
    desired = desired_quotas(settings, targets, materials, operator)
    content = source.read_bytes()
    if source != issued:
        atomic(issued, content)
    # Keep issued routes and Worker overrides intact when only reloading Edge.
    if validate_only and effective.exists():
        content = effective.read_bytes()
    if "edge" in targets:
        content = b"".join(
            line
            for line in content.splitlines(keepends=True)
            if not line.startswith(b"WEB_ENDPOINTS=")
        )
        peers = fields(operator.read_bytes()).get("WEB_ENDPOINTS")
        if peers:
            validated = web_endpoints({**settings, "WEB_ENDPOINTS": peers})
            content = (
                content.rstrip(b"\n") + b"\nWEB_ENDPOINTS=" + ",".join(validated).encode() + b"\n"
            )
    if validate_only:
        if not effective.exists() or effective.read_bytes() != content:
            atomic(effective, content)
        return
    overrides = {
        node: limits
        for node, limits in desired.items()
        if limits != quotas(settings["WORKERS"][node])
    }
    if overrides:
        content += b"\nWORKER_OVERRIDES='" + encode(overrides) + b"'\n"
    current = config(effective) if effective.exists() else settings
    if desired:
        network = sandbox_network(fields(operator.read_bytes()))
        require(
            not live.intersection(desired) or sandbox_network(current) == network,
            "请先停止本机 Worker 再修改 MOSSWORK_SANDBOX_NETWORK",
        )
        if network != sandbox_network(settings):
            content = b"".join(
                line
                for line in content.splitlines(keepends=True)
                if not line.startswith(b"MOSSWORK_SANDBOX_NETWORK=")
            )
            content = (
                content.rstrip(b"\n") + b"\nMOSSWORK_SANDBOX_NETWORK=" + network.encode() + b"\n"
            )
    changes = {
        node
        for node, limits in desired.items()
        if limits != quotas(effective_worker(current, node, settings["WORKERS"][node]))
    }
    if pending.exists():
        changes.update(json.loads(pending.read_bytes()))
    require(changes <= desired.keys(), "请核对本机未完成的 Worker 配额调整")
    require(not changes.intersection(live), "请先停止要调整配额的 Worker")
    require(not changes.intersection(settings["REVOKED_WORKERS"]), "不能调整已撤销的 Worker")
    if changes:
        # A lost response may hide a successful update, even if the operator later
        # reverts site.env. Reconcile these IDs on retry before allowing startup.
        atomic(pending, encode(sorted(changes)))
        for node in sorted(changes):
            configure(materials[node], desired[node])
    atomic(effective, content)
    pending.unlink(missing_ok=True)


def main():
    try:
        apply(
            STATE,
            OPERATOR,
            set(os.environ["LIVE_WORKERS"].split(",")),
            validate_only=os.environ.get("VALIDATE_ONLY") == "1",
        )
    except EnrollmentError as exc:
        sys.exit(str(exc))
    except (
        InvalidSignature,
        tarfile.TarError,
        ValueError,
        KeyError,
        TypeError,
        OSError,
        http.client.HTTPException,
    ):
        sys.exit("请核对原签发材料、config/site.env 和 Control 节点入口。")


if __name__ == "__main__":
    main()
