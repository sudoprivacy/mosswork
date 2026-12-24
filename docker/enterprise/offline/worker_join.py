"""First enrollment and resource changes for the local Worker."""

import hashlib
import hmac
import http.client
import ipaddress
import json
import re
import secrets
import ssl
import sys
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from manage import runtime_env_file
from provisioning import STATE, atomic, config, encode

from octop import __version__


class EnrollmentError(ValueError):
    """An operator-facing message that contains no credential or connection data."""


def require(condition, message):
    if not condition:
        raise EnrollmentError(message)


def check_database(conn, site, local):
    mismatch = "业务库站点与本机配置不匹配"
    owner = conn.execute("SELECT identity FROM public.offline_site").fetchone()
    dynamic = conn.execute(
        "SELECT value FROM public.settings WHERE key='execution.dynamic_site'"
    ).fetchone()
    require(owner == (site,) and dynamic == (site,), mismatch)
    legacy = conn.execute(
        "SELECT value FROM public.settings WHERE key='execution.legacy_upgrade'"
    ).fetchone()
    if legacy:
        record = json.loads(legacy[0])
        require(
            isinstance(record, dict)
            and record.get("site") == site
            and "business_binding" in record,
            mismatch,
        )
        expected = record["business_binding"]
        table = conn.execute("SELECT to_regclass('public.mosswork_offline_binding')").fetchone()
        if expected is None:
            require(table == (None,), mismatch)
            return None
        require(table and table[0] is not None, mismatch)
    else:
        expected = local["binding"]
    require(isinstance(expected, str) and expected, mismatch)
    binding = conn.execute(
        "SELECT fingerprint FROM public.mosswork_offline_binding WHERE purpose='business'"
    ).fetchone()
    require(binding == (expected,), mismatch)
    return expected


def exchange(site, url, key, body, operation):
    endpoint = urlsplit(url)
    host = endpoint.hostname
    require(host and endpoint.path in ("", "/") and not endpoint.username, "请核对 WORKER_JOIN_URL")
    if endpoint.scheme == "https":
        ca = site / "tls/control-ca.pem"
        context = ssl.create_default_context(cafile=str(ca) if ca.exists() else None)
        conn = http.client.HTTPSConnection(host, endpoint.port, timeout=20, context=context)
    else:
        address = ipaddress.IPv4Address(host)
        require(
            endpoint.scheme == "http"
            and any(
                address in ipaddress.ip_network(net)
                for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            ),
            "HTTP 入口必须是已确认的 Edge 私网 IPv4 地址",
        )
        conn = http.client.HTTPConnection(host, endpoint.port, timeout=20)
    try:
        conn.request(
            "POST",
            "/_cluster/worker/" + operation,
            encode(body),
            {"Content-Type": "application/json", "Authorization": "Bearer " + key},
        )
        response = conn.getresponse()
        require(response.status != 429, "Worker 登记请求过于频繁，请稍后重试。")
        require(
            response.status == 200,
            f"Worker 登记失败 (HTTP {response.status})，请核对站点、加入码、地址和资源限制",
        )
        return json.loads(response.read(131072))
    finally:
        conn.close()


def enroll(site: Path, action, stream):
    settings = config(runtime_env_file(site))
    state = site / "secrets"
    saved = state / "worker.json"
    pending = state / "worker-pending.json"
    node = settings["WORKER_ID"]
    worker = settings["WORKERS"][node]
    resources = {
        "sandbox_slots": worker["sandbox_slots"],
        "tasks_per_sandbox": worker["tasks_per_sandbox"],
        "sandbox_memory": worker["sandbox_memory"],
        "sandbox_cpus": worker.get("sandbox_cpus", 1),
        "sandbox_pids_limit": worker.get("sandbox_pids_limit", 128),
    }
    url = settings["WORKER_JOIN_URL"].rstrip("/")
    body = {
        "node": node,
        "site": settings["SITE_ID"],
        "version": __version__,
        "origin": f"http://{worker['ip']}:{worker['port']}",
        "resources": resources,
    }
    local = json.loads((state / "local.json").read_bytes())
    db = local.get("worker_pg") or local["business_pg"]
    with psycopg.connect(db["url"], connect_timeout=8) as conn:
        binding = check_database(conn, body["site"], local)
        if action == "resume":
            prior = json.loads(saved.read_bytes())
            require(
                prior["node"] == node and prior["site"] == body["site"], "本机 Worker 身份不匹配"
            )
            row = conn.execute(
                "SELECT value FROM public.settings WHERE key=%s", ("execution.enrollment." + node,)
            ).fetchone()
            expected = json.loads(row[0]).get("digest") if row else None
            require(
                isinstance(expected, str)
                and hmac.compare_digest(
                    expected, hashlib.sha256(prior["token"].encode()).hexdigest()
                ),
                "本机 Worker 身份已失效，请在 Control 核对节点登记状态。",
            )
    if action == "resume":
        if prior.get("origin") == body["origin"] and prior.get("resources") == resources:
            if "business_binding" not in prior or prior["business_binding"] != binding:
                atomic(saved, encode({**prior, "business_binding": binding}))
            return
        result = exchange(site, url, prior["token"], body, "configure")
        token = prior["token"]
    else:
        require(not saved.exists(), "已有本机 Worker 身份")
        if action == "local":
            issued = json.load(stream)
            require(
                issued["site"] == body["site"] and issued["url"].rstrip("/") == url,
                "本机签发信息与节点地址不一致",
            )
            key = issued["code"]
        else:
            key = stream.readline().strip()
        require(re.fullmatch(r"[A-Za-z0-9_-]{32,256}", key), "请输入完整的加入码")
        if not pending.exists():
            atomic(
                pending,
                encode(
                    {"token": secrets.token_urlsafe(32), "request_id": secrets.token_urlsafe(32)}
                ),
            )
        request = json.loads(pending.read_bytes())
        token = request["token"]
        result = exchange(site, url, key, {**body, **request}, "join")
    require(result["site"] == body["site"] and result["node"] == node, "节点登记返回身份不匹配")
    fields = {k: result[k] for k in ("public", "identity", "im_endpoint", "public_url")}
    atomic(saved, encode({**body, **fields, "token": token, "business_binding": binding}))
    pending.unlink(missing_ok=True)
    print(f"节点 {node} 配置已登记")


def main():
    try:
        enroll(STATE, sys.argv[1], sys.stdin)
    except psycopg.Error:
        sys.exit(
            "无法连接业务库或读取节点表，请核对数据库配置和 Control 迁移状态。仅支持 SSL 的旧库无法使用新站的非 SSL 连接。"
        )
    except ssl.SSLError:
        sys.exit("Edge 证书校验失败，请核对节点地址和 tls/control-ca.pem。")
    except EnrollmentError as exc:
        sys.exit(str(exc))
    except (KeyError, TypeError, OSError, http.client.HTTPException, ValueError):
        sys.exit("请检查节点身份、Control 服务和 Edge 节点入口。")


if __name__ == "__main__":
    main()
