"""Company-only process entry: JSONL IPC; deliberately starts no HTTP server."""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import sys
from typing import Any

from octop.infra.company_runtime.rpc_errors import rpc_failure
from octop.infra.company_runtime.runtime import EnterpriseRuntime
from octop.infra.error_diagnostics import log_exception
from octop.infra.utils.error_context import error_scope, request_id


def main() -> None:
    # Windows redirected pipes may otherwise use the legacy GBK code page.
    # JSONL and diagnostics must accept the same Unicode as model/file content.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    output = sys.stdout
    # Third-party diagnostics must not corrupt the IPC stream or expose credentials.
    sys.stdout = sys.stderr

    def emit(value: Any) -> None:
        output.write(
            json.dumps(
                value,
                ensure_ascii=False,
                default=lambda obj: obj.model_dump() if hasattr(obj, "model_dump") else str(obj),
            )
            + "\n"
        )
        output.flush()

    async def run() -> None:
        runtime = EnterpriseRuntime(emit)
        loop = asyncio.get_running_loop()
        current = asyncio.current_task()
        if sys.platform != "win32" and current:
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, current.cancel)
        try:
            while True:
                line = await loop.run_in_executor(None, sys.stdin.readline)
                if not line:
                    break
                request: dict[str, Any] = {}
                method = ""
                try:
                    if len(line) > 2 * 1024 * 1024:
                        raise ValueError("ipc_request_too_large")
                    document = json.loads(line)
                    if not isinstance(document, dict) or not isinstance(
                        document.get("method"), str
                    ):
                        raise ValueError("invalid_runtime_request")
                    request = document
                    method, params = request["method"], request.get("params", {})
                except (ValueError, TypeError) as exc:
                    log_exception(logging.getLogger(__name__), "Invalid company RPC request", exc)
                    emit({"id": request.get("id"), **rpc_failure(method, exc)})
                    continue
                if not isinstance(params, dict):
                    emit(
                        {
                            "id": request.get("id"),
                            **rpc_failure(method, ValueError("invalid_runtime_params")),
                        }
                    )
                    continue
                with error_scope(
                    request=params.get("request_id") or params.get("task_id") or "",
                    task=params.get("task_id") or "",
                    thread=params.get("thread_id") or "",
                ):
                    try:
                        if method == "initialize":
                            result = await runtime.initialize(params)
                        elif method == "renew_credential" and runtime.client is not None:
                            runtime.client.replace_credential(params["credential"])
                            result = {}
                        elif method == "status":
                            result = runtime.status()
                        elif method == "start":
                            result = await runtime.start(params)
                        elif method == "reconcile":
                            result = await runtime.reconcile(params)
                        elif method == "cancel":
                            result = await runtime.cancel(params)
                        elif method == "steer":
                            result = runtime.steering.send(params)
                        elif method == "steer_remove":
                            result = runtime.steering.remove(params)
                        elif method == "hitl_resume":
                            result = runtime.steering.approvals.resolve(params)
                        else:
                            raise ValueError("unknown_runtime_method")
                        emit({"id": request.get("id"), "result": result})
                    except Exception as exc:
                        log_exception(
                            logging.getLogger(__name__), f"Company RPC failed method={method}", exc
                        )
                        emit(
                            {
                                "id": request.get("id"),
                                **(
                                    {"request_id": identifier}
                                    if (identifier := request_id.get())
                                    else {}
                                ),
                                **rpc_failure(method, exc),
                            }
                        )
        finally:
            await runtime.close()

    asyncio.run(run())


if __name__ == "__main__":
    main()
