"""Controlled local HTTP server for credential broker E2E/endpoint tests.

Supports the five auth-protocol simulations (Basic / X-Api-Key / Bearer,
OAuth2 authorize + token, client_credentials token) and records every
request's auth headers so tests can assert what actually reached the wire.
"""

from __future__ import annotations

import asyncio
import base64
import json
import urllib.parse


class ControlledCredentialServer:
    def __init__(self) -> None:
        self.requests: list[dict[str, str]] = []
        self.server: asyncio.AbstractServer | None = None
        self.base_url = ""
        self.oauth_codes: list[str] = []

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    def auth_of(self, path: str) -> dict[str, str] | None:
        for req in reversed(self.requests):
            if req["path"].split("?")[0] == path:
                return {"authorization": req["authorization"], "x_api_key": req["x_api_key"]}
        return None

    def count_at(self, path: str) -> int:
        return sum(1 for r in self.requests if r["path"].split("?")[0] == path)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = (await reader.readline()).decode("utf-8").strip()
            if not request_line:
                return
            method, target, _version = request_line.split(" ", 2)
            headers: dict[str, str] = {}
            while True:
                line = (await reader.readline()).decode("utf-8").strip()
                if not line:
                    break
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()
            body = b""
            if int(headers.get("content-length", "0") or 0) > 0:
                body = await reader.readexactly(int(headers["content-length"]))
            path = target.split("?")[0]
            query = urllib.parse.parse_qs(target.split("?")[1]) if "?" in target else {}
            self.requests.append(
                {
                    "method": method,
                    "path": target,
                    "authorization": headers.get("authorization", ""),
                    "x_api_key": headers.get("x-api-key", ""),
                    "content_type": headers.get("content-type", ""),
                }
            )
            status, ctype, payload, extra_headers = self._route(method, path, query, body, headers)
            data = payload.encode("utf-8")
            header_lines = (
                f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(data)}\r\n"
            )
            for key, value in extra_headers.items():
                header_lines += f"{key}: {value}\r\n"
            writer.write((header_lines + "Connection: close\r\n\r\n").encode("utf-8") + data)
            await writer.drain()
        except Exception:  # noqa: BLE001 - test server must never crash the run
            pass
        finally:
            writer.close()

    def _route(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        body: bytes,
        headers: dict[str, str],
    ) -> tuple[int, str, str, dict[str, str]]:
        def ok() -> tuple[int, str, str, dict[str, str]]:
            return 200, "application/json", json.dumps({"ok": True}), {}

        def unauthorized() -> tuple[int, str, str, dict[str, str]]:
            return 401, "application/json", json.dumps({"error": "bad credentials"}), {}

        def redirect(location: str) -> tuple[int, str, str, dict[str, str]]:
            return 302, "text/plain", "", {"Location": location}

        if path == "/api/basic":
            expected = "Basic " + base64.b64encode(b"e2e-user:e2e-pass").decode()
            return ok() if headers.get("authorization") == expected else unauthorized()
        if path == "/api/header":
            return ok() if headers.get("x-api-key") == "e2e-key" else unauthorized()
        if path == "/api/bearer":
            auth = headers.get("authorization", "")
            return (
                ok()
                if auth
                in ("Bearer e2e-token", "Bearer oauth-at", "Bearer oauth-at2", "Bearer cc-at")
                else unauthorized()
            )
        if path == "/oauth2/authorize" and method == "GET":
            state = query.get("state", [""])[0]
            code = f"code-{len(self.oauth_codes)}"
            self.oauth_codes.append(code)
            return redirect(
                f"/api/credentials/oauth2/callback?code={code}&state={urllib.parse.quote(state)}"
            )
        if path == "/oauth2/token" and method == "POST":
            form = urllib.parse.parse_qs(body.decode("utf-8"))
            grant = form.get("grant_type", [""])[0]
            if grant == "authorization_code":
                if form.get("code", [""])[0] not in self.oauth_codes:
                    return 400, "application/json", json.dumps({"error": "bad code"}), {}
                return (
                    200,
                    "application/json",
                    json.dumps(
                        {
                            "access_token": "oauth-at",
                            "refresh_token": "oauth-rt",
                            "expires_in": 3600,
                        }
                    ),
                    {},
                )
            if grant == "refresh_token":
                if form.get("refresh_token", [""])[0] != "oauth-rt":
                    return 400, "application/json", json.dumps({"error": "bad rt"}), {}
                return (
                    200,
                    "application/json",
                    json.dumps({"access_token": "oauth-at2", "expires_in": 3600}),
                    {},
                )
            if grant == "client_credentials":
                if (
                    form.get("client_id", [""])[0] != "cc-id"
                    or form.get("client_secret", [""])[0] != "cc-secret"
                ):
                    return 401, "application/json", json.dumps({"error": "bad client"}), {}
                return (
                    200,
                    "application/json",
                    json.dumps({"access_token": "cc-at", "expires_in": 3600}),
                    {},
                )
            return 400, "application/json", json.dumps({"error": "bad grant"}), {}
        if path == "/api/redirect-same":
            return redirect("/api/basic")
        if path == "/api/redirect-evil":
            return redirect("http://127.0.0.1:9/api/basic")
        return 404, "application/json", json.dumps({"error": "not found"}), {}
