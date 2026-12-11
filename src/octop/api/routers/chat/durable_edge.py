"""Multiplex existing dashboard frames between Control admission and the live Worker."""

import asyncio
import json
from typing import Any

import httpx
from fastapi import WebSocket, WebSocketDisconnect

from octop.api.routers.chat.durable import is_text_turn


async def control_chat(
    socket: WebSocket, client: httpx.AsyncClient, control: str, agent: str, token: str
) -> str | None:
    """Return the untouched first live frame when the socket needs the Worker."""
    endpoint = f"{control}/api/executions/dashboard/{agent}"
    headers = {"Authorization": "Bearer " + token}
    cursor: dict[str, Any] | None = None
    subscription = False
    received: asyncio.Task[str] | None = None
    await socket.accept()
    try:
        while True:
            if received is None:
                received = asyncio.create_task(socket.receive_text())
            if cursor is not None:
                response = await client.get(endpoint + "/events", headers=headers, params=cursor)
                response.raise_for_status()
                page = response.json()
                if subscription:
                    await socket.send_json(
                        {
                            "type": "turn_status",
                            "thread_id": cursor["thread_id"],
                            "active": bool(
                                page["run_id"] and (page["frames"] or not page["settled"])
                            ),
                        }
                    )
                    subscription = False
                cursor["run_id"] = page["run_id"]
                for frame in page["frames"]:
                    await socket.send_json(frame)
                    cursor.update(after=frame["event_seq"], index=frame["event_index"])
                if page["settled"]:
                    cursor = None
            done, _ = await asyncio.wait({received}, timeout=0.25 if cursor else None)
            if not done:
                continue
            raw = received.result()
            received = None
            if len(raw.encode()) > 1024 * 1024:
                await socket.close(1009)
                return None
            try:
                payload = json.loads(raw)
            except ValueError:
                return raw
            if not isinstance(payload, dict):
                return raw
            kind = payload.get("type")
            thread = payload.get("thread_id")
            if kind == "ping":
                await socket.send_json({"type": "pong"})
            elif is_text_turn(payload):
                response = await client.post(
                    endpoint, headers=headers, json=payload, follow_redirects=False
                )
                if (
                    response.status_code == 409
                    and response.json().get("detail") == "interactive_turn_requires_worker"
                ):
                    return raw
                response.raise_for_status()
                admission = response.json()
                receipt = admission["receipt"]
                await socket.send_json(receipt)
                cursor = {
                    "thread_id": thread,
                    "run_id": admission["run_id"],
                    "after": receipt["event_seq"],
                    "index": receipt["event_index"],
                }
            elif kind == "subscribe" and (
                payload.get("execution_id") or payload.get("replay_cloud") is True
            ):
                after, index = payload.get("event_seq", 0), payload.get("event_index", -1)
                if (
                    not isinstance(thread, str)
                    or not thread
                    or type(after) is not int
                    or after < 0
                    or type(index) is not int
                    or index < -1
                ):
                    await socket.send_json({"type": "error", "message": "invalid execution cursor"})
                    continue
                cursor = {"thread_id": thread, "after": after, "index": index}
                if run := payload.get("execution_id"):
                    if not isinstance(run, str):
                        await socket.send_json(
                            {"type": "error", "message": "invalid execution cursor"}
                        )
                        cursor = None
                        continue
                    cursor["run_id"] = run
                subscription = True
            elif (
                kind == "cancel"
                and cursor
                and thread == cursor["thread_id"]
                and cursor.get("run_id")
            ):
                run = cursor["run_id"]
                response = await client.post(
                    f"{control}/api/executions/{run}/cancel",
                    headers=headers,
                    json={"request_id": f"ws-cancel:{run}"},
                )
                response.raise_for_status()
            else:
                return raw
    except WebSocketDisconnect:
        return None
    except httpx.HTTPStatusError as exc:
        response = exc.response
        if response.status_code in {401, 403, 404}:
            await socket.close(4001 if response.status_code == 401 else 4003)
        else:
            body = (
                response.json()
                if response.headers.get("content-type", "").startswith("application/json")
                else {}
            )
            await socket.send_json(
                {
                    "type": "error",
                    "message": body.get("message") or body.get("detail") or "execution unavailable",
                }
            )
            await socket.send_json({"type": "done"})
            await socket.close(1013)
    except httpx.RequestError:
        await socket.close(1013)
    finally:
        if received is not None:
            received.cancel()
            await asyncio.gather(received, return_exceptions=True)
    return None
