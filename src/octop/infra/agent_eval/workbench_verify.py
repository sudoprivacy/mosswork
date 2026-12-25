"""Standalone WorkBench adapter. Run with the checkout's own Python environment."""

import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any


def serve() -> None:
    import pandas as pd
    from src.data_generation.data_generation_utils import HARDCODED_CURRENT_TIME
    from src.evals.actions import convert_intermediate_step_to_function_call
    from src.evals.metrics import compute_metrics
    from src.tools.tool import tool_to_openai_schema
    from src.tools.toolkits import all_tools, tools_with_side_effects

    tools = {tool.name: tool for tool in all_tools}
    actions: list[str] = []

    def send(data: Any) -> None:
        print(json.dumps(data, ensure_ascii=False, default=str), file=sys.__stdout__, flush=True)

    send(
        {
            "time": str(HARDCODED_CURRENT_TIME),
            "tools": [
                {
                    **tool_to_openai_schema(tool)["function"],
                    "writes": tool in tools_with_side_effects,
                }
                for tool in all_tools
            ],
        }
    )
    for line in sys.stdin:
        request = json.loads(line)
        if "tool" in request:
            name = request["tool"]
            args = request["args"]
            try:
                value = tools[name](**args)
            except (
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                AttributeError,
                OverflowError,
            ) as exc:
                send({"output": f"Invalid arguments: {exc}", "rejected": True})
                continue
            actions.append(convert_intermediate_step_to_function_call(name, args))
            send({"output": value})
            continue

        # WorkBench replays both action lists from pristine state and applies its
        # own normalization, side-effect and exact-match rules.
        task = request["task"]
        truth = pd.DataFrame([{"task": task, "outcome": request["outcome"]}])
        predictions = pd.DataFrame([{"task": task, "function_calls": actions, "error": ""}])
        scored = compute_metrics(truth, predictions).iloc[0]
        send(
            {
                "actions": actions,
                **{
                    key: bool(scored[key])
                    for key in ("correct", "unwanted_side_effects", "exact_match")
                },
            }
        )
        return


if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))
    with redirect_stdout(sys.stderr):
        serve()
