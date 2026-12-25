"""Approve a signed Vault preview on the initiating ACP connection."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

ToolReview = Callable[[str, str, tuple[str, ...]], Awaitable[str | None]]


@dataclass(frozen=True)
class OperationReview:
    directory: Path
    owner: int
    agent: str
    binding: str | None

    def _verify(self, session: str, challenge: str) -> dict:
        directory = self.directory
        if directory.resolve() != directory or not directory.is_dir():
            raise PermissionError
        server = x509.load_pem_x509_certificate((directory / "server.pem").read_bytes())
        public = server.public_key()
        if (
            not isinstance(public, ec.EllipticCurvePublicKey)
            or not isinstance(public.curve, ec.SECP256R1)
            or not server.not_valid_before_utc.timestamp()
            <= time.time()
            < server.not_valid_after_utc.timestamp()
        ):
            raise PermissionError
        claims = jwt.decode(
            challenge,
            public,
            algorithms=["ES256"],
            issuer="nexus-vault",
            audience="vault-owner",
            options={"require": ["iat", "exp", "jti", "placement"]},
        )
        if (
            claims.get("agent") != self.agent
            or type(claims.get("owner")) is not int
            or claims["owner"] != self.owner
            or claims["placement"] != self.binding
            or claims.get("session") != session
            or not re.fullmatch(r"[0-9a-f]{64}", claims["jti"])
            or claims["exp"] - claims["iat"] > 120
            or not isinstance(claims.get("details"), dict)
        ):
            raise PermissionError
        return claims["details"]

    def _sign(self, session: str, challenge: str) -> str:
        # Read the pins again after the human decision. Rotation or withdrawal
        # while the dialog was open invalidates the request.
        self._verify(session, challenge)
        path = self.directory / "client-key.pem"
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise PermissionError
        key = serialization.load_pem_private_key(path.read_bytes(), None)
        if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(
            key.curve, ec.SECP256R1
        ):
            raise PermissionError
        now = int(time.time())
        return jwt.encode(
            {
                "iss": "vault-owner",
                "aud": "nexus-vault",
                "iat": now,
                "exp": now + 15,
                "decision": "allow_once",
                "jti": hashlib.sha256(challenge.encode()).hexdigest(),
            },
            key,
            algorithm="ES256",
        )

    async def review(
        self, session: str, challenge: str, ask: Callable[[str], Awaitable[bool]]
    ) -> str | None:
        if not isinstance(challenge, str) or not 0 < len(challenge) <= 65536:
            return None
        try:
            details = await asyncio.to_thread(self._verify, session, challenge)
            if await ask(json.dumps(details, ensure_ascii=False, indent=2, allow_nan=False)):
                return await asyncio.to_thread(self._sign, session, challenge)
        except (jwt.InvalidTokenError, TypeError, ValueError, OSError, KeyError):
            pass
        return None


def operation_review(
    engine: str, owner: int, agent: str, binding: str | None
) -> OperationReview | None:
    directory = os.environ.get("MOSSWORK_VAULT_REVIEW_KEYS")
    if (
        engine != "sudocode"
        or not directory
        or not Path(directory).is_absolute()
        or not re.fullmatch("[a-f0-9]{32}", agent)
    ):
        return None
    if binding is None:
        from octop.infra.backend.isolation import isolation_enabled

        if not isolation_enabled():
            return None
    return OperationReview(Path(directory).resolve(strict=False) / agent, owner, agent, binding)
