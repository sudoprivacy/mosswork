"""Stdlib-only, command-lifetime HTTP adapter. Runs inside the execution namespace.

The parent supplies ephemeral handles on stdin and receives typed HTTP requests
on stdout. Only the parent knows the upstream origin and credential. EOF stops
the listener, including when the worker or the command disappears.
"""

import base64
import json
import queue
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlsplit


def main() -> None:
    handles = json.loads(sys.stdin.buffer.readline(8192))
    replies: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, format: str, *args: Any) -> None:
            pass  # Request paths contain command-scoped handles.

        def dispatch(self) -> None:
            try:
                if self.headers.get("Transfer-Encoding") or len(self.path) > 4096:
                    raise ValueError
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 <= size <= 128 * 1024 * 1024:
                    raise ValueError
                url = urlsplit(self.path)
                if url.scheme or url.netloc or url.fragment:
                    raise ValueError
                token, _, rest = url.path.lstrip("/").partition("/")
                alias = handles.get(token)
                if alias:
                    path = "/" + rest
                else:
                    token = self.headers.get("X-API-Key") or self.headers.get(
                        "Authorization", ""
                    ).removeprefix("Bearer ")
                    alias = handles.get(token)
                    path = url.path
                if not alias:
                    self.send_error(403)
                    return
                pairs = parse_qsl(url.query, keep_blank_values=True, max_num_fields=16)
                query = dict(pairs)
                if len(query) != len(pairs):
                    raise ValueError
                request = {"alias": alias, "method": self.command, "path": path, "query": query}
                if alias == "SHAREONE_BASE_URL" and self.headers.get("X-Mosswork-Public") == "1":
                    request["public"] = True
                key = self.headers.get("Idempotency-Key")
                if key:
                    request["idempotency_key"] = key
                mime = self.headers.get("Content-Type", "")
                binary = (
                    alias == "SHAREONE_BASE_URL"
                    and path == "/api/v1/files"
                    and mime == "application/octet-stream"
                ) or (
                    alias == "ZENTAO_BASE_URL"
                    and mime.startswith(
                        ("multipart/form-data;", "application/x-www-form-urlencoded")
                    )
                )
                page = (
                    alias == "SHAREONE_BASE_URL"
                    and mime == "application/json"
                    and size > 65536
                    and (
                        (self.command == "POST" and path == "/api/v1/pages")
                        or (self.command == "PUT" and path.startswith("/api/v1/pages/"))
                    )
                )
                if binary or page:
                    transfer = secrets.token_hex(16)
                    offset = 0
                    while True:
                        chunk = self.rfile.read(min(size - offset, 32768))
                        if not chunk and offset < size:
                            raise ValueError
                        request["transfer"] = {
                            "id": transfer,
                            "offset": offset,
                            "size": size,
                            "mime": mime,
                            "data": base64.b64encode(chunk).decode(),
                        }
                        print(json.dumps(request), flush=True)
                        response = replies.get(timeout=120)
                        offset += len(chunk)
                        if offset == size or response["status"] != 100:
                            break
                else:
                    if size > 65536:
                        raise ValueError
                    body = json.loads(self.rfile.read(size)) if size else None
                    if body is not None and not isinstance(body, dict):
                        raise ValueError
                    request["body"] = body
                    print(json.dumps(request), flush=True)
                    response = replies.get(timeout=60)
                file_size = response.get("file_size")
                if file_size is not None:
                    self.send_response(response["status"])
                    self.send_header("Content-Type", response["content_type"])
                    self.send_header("Content-Length", str(file_size))
                    if response.get("disposition"):
                        self.send_header("Content-Disposition", response["disposition"])
                    self.end_headers()
                    while True:
                        self.wfile.write(base64.b64decode(response["text"], validate=True))
                        if not response.get("continuation"):
                            return
                        request["transfer"] = {"continuation": response["continuation"]}
                        request.pop("body", None)
                        print(json.dumps(request), flush=True)
                        response = replies.get(timeout=60)
                        if response.get("file_size") is None:
                            self.close_connection = True
                            return
                data = response["text"].encode()
                self.send_response(response["status"])
                self.send_header("Content-Type", response["content_type"])
                if response.get("retry_after"):
                    self.send_header("Retry-After", response["retry_after"])
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (ValueError, UnicodeError):
                self.send_error(400)
            except queue.Empty:
                # The in-flight call may have had a side effect. Terminate the
                # whole session so a late reply cannot reach another request.
                import os

                os._exit(1)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = dispatch

    server = HTTPServer(("127.0.0.1", 0), Handler)
    print(json.dumps({"port": server.server_port}), flush=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for line in sys.stdin.buffer:
        replies.put(json.loads(line))


if __name__ == "__main__":
    main()
