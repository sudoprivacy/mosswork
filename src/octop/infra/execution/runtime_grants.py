"""Short-lived, placement-bound admission for Web-to-Worker requests."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.execution.control_tasks import authorize_instance

GRANT_HEADER = "X-Mosswork-Runtime-Grant"
_TTL = 30
_ISSUER = "mosswork-control"
_AUDIENCE = "mosswork-runtime"
_BINDINGS = ("user_id", "agent_id", "instance_id", "node_id", "incarnation", "version")


def _denied() -> MossworkError:
    return MossworkError(ErrorCode.FORBIDDEN, "runtime_grant_denied")


def team_target(path: str) -> str | None:
    match = re.fullmatch(r"/api/teams/([^/]+)/?", path)
    return match[1] if match and match[1] != "template" else None


def _check_target(agent: str, path: str, method: str) -> None:
    if (
        method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "WEBSOCKET"}
        or len(path) > 2048
        or not re.fullmatch(r"/api/[^?#%\\\x00-\x1f\x7f]+", path)
        or any(segment in {"", ".", ".."} for segment in path[1:].removesuffix("/").split("/"))
    ):
        raise _denied()
    team = team_target(path)
    if team is not None:
        if team != agent or method not in {"GET", "PATCH", "DELETE"}:
            raise _denied()
        return
    match = re.match(r"^/api/(?:plugins/)?agents/([^/]+)(?:/|$)", path)
    if (
        not match
        or match[1] != agent
        or path.rstrip("/")
        in {f"/api/agents/{agent}/private-instance", f"/api/agents/{agent}/read"}
        or (
            method == "WEBSOCKET"
            and path not in {f"/api/agents/{agent}/chat/ws", f"/api/agents/{agent}/terminal/ws"}
        )
    ):
        raise _denied()


def _private_key() -> Ed25519PrivateKey:
    try:
        pem = Path(os.environ["MOSSWORK_RUNTIME_GRANT_PRIVATE_KEY_FILE"]).read_bytes()
        key = serialization.load_pem_private_key(pem, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError
        return key
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise MossworkError(ErrorCode.RUNTIME_UNAVAILABLE, "runtime_grant_key_unavailable") from exc


def _public_key() -> Ed25519PublicKey:
    try:
        pem = Path(os.environ["MOSSWORK_RUNTIME_GRANT_PUBLIC_KEY_FILE"]).read_bytes()
        key = serialization.load_pem_public_key(pem)
        if not isinstance(key, Ed25519PublicKey):
            raise ValueError
        return key
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise MossworkError(ErrorCode.RUNTIME_UNAVAILABLE, "runtime_grant_key_unavailable") from exc


async def _grant_subject(
    server: Any, user: int, agent: str, path: str, method: str
) -> tuple[int, int]:
    # These management handlers allow an administrator to act on the owner's instance.
    team = team_target(path)
    if team or (method == "GET" and path.rstrip("/") == f"/api/agents/{agent}/status"):
        row = await server.management_io.run(server.services.agent_repo.get, agent)
        if row is None or row.user_id is None or (team and row.kind != "team"):
            raise MossworkError(ErrorCode.NOT_FOUND, "Expert not available")
        if row.user_id != user:
            actor = await server.management_io.run(server.user_manager.get_by_id, user)
            if actor is None or not actor.is_admin:
                raise MossworkError(ErrorCode.NOT_FOUND, "Expert not available")
            return int(row.user_id), int(row.id)
    return user, await authorize_instance(server, user, agent)


async def issue_runtime_grant(
    server: Any, *, user: int, agent: str, path: str, method: str
) -> dict[str, Any]:
    _check_target(agent, path, method)
    owner, instance = await _grant_subject(server, user, agent, path, method)

    def issue() -> dict[str, Any]:
        placement = server.services.execution_repo.runtime_grant(owner, agent)
        if (placement["user_id"], placement["agent_id"], placement["instance_id"]) != (
            owner,
            agent,
            instance,
        ):
            raise _denied()
        now = int(time.time())
        claims = {name: placement[name] for name in _BINDINGS}
        if owner != user:
            claims["actor_id"] = user
        claims.update(iss=_ISSUER, aud=_AUDIENCE, iat=now, exp=now + _TTL, path=path, method=method)
        token = jwt.encode(claims, _private_key(), algorithm="EdDSA")
        return {"token": token, "origin": placement["origin"], "expires_at": now + _TTL}

    grant: dict[str, Any] = await server.management_io.run(issue)
    return grant


async def verify_runtime_grant(
    server: Any,
    token: str,
    *,
    user: int,
    agent: str,
    node: str,
    incarnation: str,
    path: str,
    method: str,
) -> None:
    _check_target(agent, path, method)
    if not token or len(token) > 8192:
        raise _denied()

    def decode() -> dict[str, Any]:
        try:
            claims = jwt.decode(
                token,
                _public_key(),
                algorithms=["EdDSA"],
                issuer=_ISSUER,
                audience=_AUDIENCE,
                # Control and Worker may straddle a second boundary. Expiry
                # is checked without leeway again after the placement lookup.
                leeway=1,
                options={"require": ["iat", "exp", "iss", "aud", "path", "method", *_BINDINGS]},
            )
        except (jwt.InvalidTokenError, TypeError, ValueError) as exc:
            raise _denied() from exc
        if (
            type(claims["iat"]) is not int
            or type(claims["exp"]) is not int
            or not 0 < claims["exp"] - claims["iat"] <= _TTL
            or (
                claims.get("actor_id", claims["user_id"]),
                claims["agent_id"],
                claims["node_id"],
                claims["incarnation"],
                claims["path"],
                claims["method"],
            )
            != (user, agent, node, incarnation, path, method)
        ):
            raise _denied()
        return claims

    claims = await server.management_io.run(decode)
    owner, instance = await _grant_subject(server, user, agent, path, method)
    if (owner, instance) != (claims["user_id"], claims["instance_id"]):
        raise _denied()
    placement = await server.management_io.run(
        server.services.execution_repo.runtime_grant, owner, agent
    )
    if any(claims[name] != placement[name] for name in _BINDINGS) or claims["exp"] <= time.time():
        raise _denied()
