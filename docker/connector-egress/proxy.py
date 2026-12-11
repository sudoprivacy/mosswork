"""HTTPS CONNECT over a volume-mounted Unix socket. Pin a validated public address."""

import asyncio
import ipaddress
import os
import socket
from pathlib import Path

SOCKET = Path("/run/egress/proxy.sock")
HOSTS = {host.strip().lower() for host in os.environ["MOSSWORK_CONNECTOR_ALLOWED_HOSTS"].split(",")}


async def copy(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


async def serve(reader, writer):
    upstream = None
    try:
        async with asyncio.timeout(140):
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            method, authority, _ = head.split(b"\r\n", 1)[0].decode("ascii").split(" ")
            host, port = authority.lower().rsplit(":", 1)
            if method != "CONNECT" or port != "443" or host not in HOSTS:
                raise ValueError
            infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
            if not addresses or any(
                not ip.is_global or ip.is_multicast or ip.is_reserved for ip in addresses
            ):
                raise ValueError
            remote, upstream = await asyncio.open_connection(str(addresses[0]), 443)
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            tasks = [
                asyncio.create_task(copy(reader, upstream)),
                asyncio.create_task(copy(remote, writer)),
            ]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except (
        OSError,
        ValueError,
        TimeoutError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
    ):
        if upstream is None:
            writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
    finally:
        if upstream:
            upstream.close()
        writer.close()


async def main():
    SOCKET.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(serve, str(SOCKET), limit=8192)
    SOCKET.chmod(0o666)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
