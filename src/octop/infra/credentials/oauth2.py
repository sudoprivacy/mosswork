"""OAuth2 authorization-code helpers for user-facing credentials.

The admin pins ``authorization_url``/``token_url`` in the template; the client
credentials live in the credential's vault payload. One-shot ``state`` tokens
bind an authorization round to (credential, user) with a short TTL.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

STATE_TTL_SECONDS = 600


@dataclass(frozen=True)
class OAuth2Flow:
    authorization_url: str
    token_url: str
    client_id: str
    client_secret: str
    redirect_uri: str


def build_authorize_url(flow: OAuth2Flow, state: str) -> str:
    params = {
        "response_type": "code",
        "client_id": flow.client_id,
        "redirect_uri": flow.redirect_uri,
        "state": state,
    }
    sep = "&" if "?" in flow.authorization_url else "?"
    return f"{flow.authorization_url}{sep}{urlencode(params)}"


async def exchange_code(flow: OAuth2Flow, code: str) -> dict[str, object]:
    """Trade the authorization code for tokens (standard form post)."""
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": flow.redirect_uri,
        "client_id": flow.client_id,
        "client_secret": flow.client_secret,
    }
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=20) as client:
        response = await client.post(flow.token_url, data=data)
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise ValueError("token endpoint returned no access_token")
    return {
        k: payload[k]
        for k in (
            "access_token",
            "refresh_token",
            "expires_in",
            "expires_at",
            "token_type",
            "scope",
        )
        if k in payload
    }


async def refresh(flow: OAuth2Flow, refresh_token: str) -> dict[str, object]:
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": flow.client_id,
        "client_secret": flow.client_secret,
    }
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=20) as client:
        response = await client.post(flow.token_url, data=data)
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise ValueError("token endpoint returned no access_token")
    return {
        k: payload[k]
        for k in (
            "access_token",
            "refresh_token",
            "expires_in",
            "expires_at",
            "token_type",
            "scope",
        )
        if k in payload
    }


class OAuth2StateStore:
    """In-memory, one-shot state tokens (single-process first release)."""

    def __init__(self) -> None:
        self._states: dict[str, tuple[int, int, int, float]] = {}

    def issue(self, credential_db_id: int, user_id: int, version: int) -> str:
        self._sweep()
        state = secrets.token_urlsafe(24)
        self._states[state] = (credential_db_id, user_id, version, time.time() + STATE_TTL_SECONDS)
        return state

    def consume(self, state: str) -> tuple[int, int, int] | None:
        """One-shot: return (credential_db_id, user_id, version) or None when invalid."""
        self._sweep()
        entry = self._states.pop(state, None)
        if entry is None:
            return None
        stored_cred, stored_user, version, expires_at = entry
        if expires_at < time.time():
            return None
        return stored_cred, stored_user, version

    def _sweep(self) -> None:
        now = time.time()
        for key in [k for k, v in self._states.items() if v[3] < now]:
            self._states.pop(key, None)
