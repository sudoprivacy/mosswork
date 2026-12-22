"""Command-line entry points for expert regression evaluation."""

import asyncio
import os
from contextlib import AsyncExitStack
from pathlib import Path

import click
import httpx
from pydantic import ValidationError

from octop.infra.agent_eval.report import write_report
from octop.infra.agent_eval.runner import read_fixtures, run
from octop.infra.agent_eval.spec import Dataset, ExpertVersion
from octop.infra.agent_eval.tracing import sync
from octop.infra.agent_eval.transport import TestServer, origin

INPUT = click.Path(exists=True, dir_okay=False, path_type=Path)
OUTPUT = click.Path(file_okay=False, path_type=Path)


@click.group("agent-eval")
def agent_eval() -> None:
    """在测试站对比专家版本并生成逐例评测报告。"""


@agent_eval.command("run")
@click.option("--server", required=True, help="测试站的 HTTP 或 HTTPS 地址。")
@click.option("--token-file", type=INPUT, help="测试账号访问令牌文件。")
@click.option("--candidate-server", help="用于比较不同构建的候选测试站。")
@click.option("--candidate-token-file", type=INPUT, help="候选测试站账号访问令牌文件。")
@click.option("--dataset", type=INPUT, required=True)
@click.option("--baseline", type=INPUT, required=True)
@click.option("--candidate", type=INPUT, required=True)
@click.option("--output", type=OUTPUT, required=True)
@click.option("--repeat", type=click.IntRange(1, 30), default=1, show_default=True)
@click.option("--concurrency", type=click.IntRange(1, 16), default=1, show_default=True)
@click.option("--timeout", type=click.FloatRange(min=1, max=3600), default=180, show_default=True)
def run_command(
    server: str,
    token_file: Path | None,
    candidate_server: str | None,
    candidate_token_file: Path | None,
    dataset: Path,
    baseline: Path,
    candidate: Path,
    output: Path,
    repeat: int,
    concurrency: int,
    timeout: float,
) -> None:
    """运行两版专家并在新目录生成 JSONL、产物及 Markdown 报告。"""
    try:
        url = origin(server)
        token = (
            token_file.read_text(encoding="utf-8")
            if token_file
            else os.environ.get("MOSSWORK_EVAL_TOKEN", "")
        ).strip()
        if not token:
            raise ValueError("请提供测试账号令牌文件或 MOSSWORK_EVAL_TOKEN")
        if bool(candidate_server) != bool(candidate_token_file):
            raise ValueError("候选测试站地址与令牌文件须同时提供")
        second_url = origin(candidate_server) if candidate_server else url
        second_token = (
            candidate_token_file.read_text(encoding="utf-8").strip()
            if candidate_token_file
            else token
        )
        if not second_token:
            raise ValueError("候选测试站令牌为空")
        cases = Dataset.model_validate_json(dataset.read_bytes())
        versions = {
            "baseline": ExpertVersion.model_validate_json(baseline.read_bytes()),
            "candidate": ExpertVersion.model_validate_json(candidate.read_bytes()),
        }
        if (
            url == second_url
            and versions["baseline"].code_revision != versions["candidate"].code_revision
        ):
            raise ValueError("比较不同代码构建时，请指定不同的基线和候选测试站")
        fixtures = read_fixtures(cases, dataset.parent)
    except ValidationError as exc:
        raise click.ClickException(
            str(exc.errors(include_input=False, include_context=False))
        ) from None
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from None

    async def execute() -> None:
        async with AsyncExitStack() as stack:
            servers = {}
            for side, address, credential in (
                ("baseline", url, token),
                ("candidate", second_url, second_token),
            ):
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        base_url=address,
                        headers={"Authorization": f"Bearer {credential}"},
                        timeout=30,
                        trust_env=False,
                    )
                )
                servers[side] = TestServer(client, address, credential)
            await run(
                servers,
                cases,
                fixtures,
                versions,
                output,
                repeat,
                concurrency,
                timeout,
            )

    try:
        asyncio.run(execute())
    except FileExistsError:
        raise click.ClickException("输出目录已存在，请指定新目录") from None
    click.echo(write_report(output))


@agent_eval.command("report")
@click.argument("output", type=click.Path(exists=True, file_okay=False, path_type=Path))
def report_command(output: Path) -> None:
    """从已有结果重建报告。"""
    try:
        click.echo(write_report(output))
    except (OSError, ValueError, KeyError) as exc:
        raise click.ClickException(f"无法读取评测结果（{type(exc).__name__}）") from None


@agent_eval.command("sync-traces")
@click.argument("output", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--langfuse-url", envvar="LANGFUSE_BASE_URL", required=True)
@click.option("--scores", is_flag=True, help="同步各项确定性断言的分数。")
def sync_command(output: Path, langfuse_url: str, scores: bool) -> None:
    """关联测试项目中的 trace，并按需补传评分。"""
    public_key = os.environ.get("LANGFUSE_PUBLIC_KEY")
    secret_key = os.environ.get("LANGFUSE_SECRET_KEY")
    if not public_key or not secret_key:
        raise click.ClickException("请提供测试项目的 LANGFUSE_PUBLIC_KEY 和 LANGFUSE_SECRET_KEY")

    async def execute() -> int:
        async with httpx.AsyncClient(
            base_url=origin(langfuse_url),
            auth=(public_key, secret_key),
            timeout=10,
            trust_env=False,
        ) as client:
            return await sync(client, output, scores=scores)

    try:
        pending = asyncio.run(execute())
        click.echo(write_report(output))
    except (OSError, ValueError, KeyError) as exc:
        raise click.ClickException(
            f"无法读取评测结果或 Langfuse 地址（{type(exc).__name__}）"
        ) from None
    if pending:
        click.echo(f"{pending} 次尝试待同步，可再次运行本命令。")
