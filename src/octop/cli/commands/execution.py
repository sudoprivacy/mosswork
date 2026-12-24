"""Local operator inspection and evidence-based reconciliation."""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import click

from octop.cli.support.db import open_cli_services, resolve_cli_locale
from octop.i18n import tr


def _worker_error(exc: ValueError) -> click.ClickException:
    key = {
        "dynamic_control_required": "control",
        "invalid_worker_join_code": "code",
        "invalid_worker_credential": "code",
        "worker_join_code_expired": "code",
        "worker_site_mismatch": "site",
        "worker_site_or_version_mismatch": "version",
        "worker_upgrade_in_progress": "upgrade",
        "unknown_worker": "unknown",
        "worker_still_in_use": "busy",
        "worker_shard_migration_required": "shards",
        "executor_stop_unconfirmed": "stop",
        "dynamic_worker_enrollment_required": "dynamic",
        "signed_worker_resources_required": "signed",
        "workspace_migration_required": "migration",
        "worker_identity_conflict": "identity",
        "invalid_worker_name": "identity",
        "invalid_worker_address": "address",
        "invalid_worker_topology": "topology",
        "worker_topology_mismatch": "topology",
        "worker_reconfiguration_required": "reconfigure",
        "invalid_worker_resources": "resources",
        "invalid_execution_limits": "resources",
        "sandbox_memory_exhausted": "memory",
        "execution_capacity_exceeded": "capacity",
        "execution_payload_too_large": "payload",
        "MOSSWORK_WORKER_URLS must map node IDs to fixed HTTP origins": "address",
        "workers must have distinct origins": "address",
    }.get(str(exc).partition(":")[0], "error")
    return click.ClickException(tr(f"execution.worker.{key}", resolve_cli_locale(migrate=False)))


@click.group()
def execution() -> None:
    """检查共享执行、确认容器停止及核对未知结果。"""


@execution.command("join-code")
@click.option("--display", is_flag=True, help="显示可直接交给节点运维人员的加入信息。")
def join_code(display: bool) -> None:
    """在动态站点 Control 本机签发一次性加入码。"""
    from octop.infra.execution.enrollment import issue_code

    with open_cli_services(migrate=False) as services:
        try:
            result = issue_code(services.execution_repo)
        except ValueError as exc:
            raise _worker_error(exc) from exc
    if display:
        locale = resolve_cli_locale(migrate=False)
        click.echo(f"{tr('execution.worker.site_label', locale)}  {result['site']}")
        click.echo(f"WORKER_JOIN_URL={result['url']}")
        click.echo(f"{tr('execution.worker.code_label', locale)}  {result['code']}")
    else:
        click.echo(json.dumps(result))


@execution.command("revoke-join-code")
def revoke_join_code() -> None:
    """撤销未使用的加入码。"""
    from octop.infra.execution.enrollment import revoke_code

    stream = click.get_text_stream("stdin")
    code = (
        click.prompt(
            tr("execution.worker.code_label", resolve_cli_locale(migrate=False)), hide_input=True
        )
        if stream.isatty()
        else stream.readline().strip()
    )
    with open_cli_services(migrate=False) as services:
        try:
            revoke_code(services.execution_repo, code)
        except ValueError as exc:
            raise _worker_error(exc) from exc
    click.echo(json.dumps({"revoked": True}))


@execution.command("remove-worker")
@click.option("--node", required=True)
def remove_worker(node: str) -> None:
    """移除已停止且无任务和归属的节点，保留历史。"""
    from octop.infra.execution.enrollment import remove_worker as retire

    with open_cli_services(migrate=False) as services:
        try:
            retire(services.execution_repo, node)
        except ValueError as exc:
            raise _worker_error(exc) from exc
    click.echo(json.dumps({"removed": node}))


@execution.command("nodes")
@click.option("--json", "as_json", is_flag=True, help="输出原始 JSON。")
@click.pass_context
def nodes(ctx: click.Context, as_json: bool) -> None:
    """列出节点、地址、启动代次及停止状态。"""
    from octop.infra.execution.enrollment import dynamic_workers

    as_json = as_json or bool((ctx.obj or {}).get("json_out"))
    with open_cli_services(migrate=False) as services:
        repo = services.execution_repo
        rows = repo.nodes(include_pending=True) if dynamic_workers() else repo.nodes()
    if as_json:
        click.echo(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    table = [("NODE", "ADDRESS", "ROLE", "STATE", "INCARNATION", "LEASE_UNTIL")]
    for row in rows:
        lease = row.get("lease_until")
        table.append(
            (
                str(row.get("node_id", "")),
                str(row.get("address") or "-"),
                str(row.get("role", "")),
                str(row.get("state", "")),
                str(row.get("incarnation", "")),
                "-" if lease is None else str(lease),
            )
        )
    widths = [max(len(cell) for cell in column) for column in zip(*table, strict=True)]
    for line in table:
        click.echo(
            "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip()
        )


@execution.command("add-worker")
@click.option("--node", required=True)
@click.option("--origin", required=True)
def add_worker(node: str, origin: str) -> None:
    """登记新执行节点的可信地址，保留已有员工、设备与工作区归属。"""
    from octop.infra.execution.enrollment import dynamic_workers
    from octop.infra.execution.shards import validate_topology

    if dynamic_workers():
        raise click.ClickException(
            tr("execution.worker.dynamic", resolve_cli_locale(migrate=False))
        )
    try:
        selected = validate_topology({node: origin})
        with open_cli_services(migrate=False) as services:
            services.execution_repo.add_worker(node, selected[node])
    except ValueError as exc:
        raise _worker_error(exc) from exc


@execution.command("inspect")
@click.argument("run_id")
def inspect_run(run_id: str) -> None:
    """列出需要人工核对的模型用量及工具回执。"""
    with open_cli_services(migrate=False) as services:
        click.echo(
            json.dumps(services.execution_repo.reconciliation(run_id), ensure_ascii=False, indent=2)
        )


@execution.command("workspaces")
@click.option("--node")
def workspaces(node: str | None) -> None:
    """按节点核对员工、专家、原拓扑与当前工作区卷。"""
    with open_cli_services(migrate=False) as services:
        click.echo(
            json.dumps(
                services.execution_repo.workspace_inventory(node), ensure_ascii=False, indent=2
            )
        )


@execution.command("freeze-workspace")
@click.argument("agent")
@click.option("--target", required=True)
@click.option("--source-boot", required=True)
def freeze_workspace(agent: str, target: str, source_boot: str) -> None:
    """冻结实例并签发一次迁移编号，供独立恢复服务核验。"""
    with open_cli_services(migrate=False) as services:
        click.echo(
            json.dumps(
                services.execution_repo.freeze_workspace(agent, target, source_boot), indent=2
            )
        )


@execution.command("stage-legacy")
@click.argument("agents", nargs=-1, required=True)
def stage_legacy(agents: tuple[str, ...]) -> None:
    """让已核对的存量实例沿用原节点和原卷，供分批切换。"""
    with open_cli_services(migrate=False) as services:
        click.echo(json.dumps({"staged": services.execution_repo.stage_legacy(agents)}))


@execution.command("apply-certificate")
@click.argument("certificate", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def apply_certificate(certificate: Path) -> None:
    """根据独立机构签名的隔离或恢复证明执行切换。"""
    from octop.infra.execution.recovery import apply_certificate as apply

    with open_cli_services(migrate=False) as services:
        try:
            result = apply(services.execution_repo, certificate)
        except (ValueError, OSError, KeyError) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(json.dumps(result, indent=2))


@execution.command("list")
@click.option(
    "--state",
    default="unknown",
    type=click.Choice(
        [
            "unknown",
            "queued",
            "running",
            "awaiting_approval",
            "cancel_requested",
            "completed",
            "failed",
            "cancelled",
        ]
    ),
)
@click.option("--after", default="")
@click.option("--limit", default=100, type=click.IntRange(1, 500))
def list_runs(state: str, after: str, limit: int) -> None:
    """按状态分页检查任务；不会输出原始请求或凭据。"""
    with open_cli_services(migrate=False) as services:
        click.echo(
            json.dumps(
                services.execution_repo.list_runs(state=state, after=after, limit=limit),
                ensure_ascii=False,
                indent=2,
            )
        )


@execution.command("drain")
@click.option("--node", required=True)
@click.option("--incarnation", required=True)
def drain(node: str, incarnation: str) -> None:
    """停止该启动代次领取新任务，保留正在执行的任务。"""
    with open_cli_services(migrate=False) as services:
        services.execution_repo.drain(node, incarnation)
    click.echo("已停止新领取；请等待现有任务完成，再停止容器。")


@execution.command("confirm-stop")
@click.option("--node", required=True)
@click.option("--incarnation", required=True)
def confirm_stop(node: str, incarnation: str) -> None:
    """检查 Docker 中执行者及所有沙箱确已停止，再记录证明。"""
    from docker.client import DockerClient

    from octop.infra.execution.stop_verifier import confirm_container_stopped

    with (
        open_cli_services(migrate=False) as services,
        closing(DockerClient.from_env(timeout=5)) as client,
    ):
        try:
            confirm_container_stopped(services.execution_repo, client, node, incarnation)
        except Exception as exc:
            raise click.ClickException(
                "停止证明未通过；保留原归属，请核对容器身份及所有沙箱状态。"
            ) from exc
    click.echo("已记录停止证明；未知任务仍须逐项核对。")


@execution.command("reconcile")
@click.argument("run_id")
@click.option("--outcome", type=click.Choice(["completed", "failed", "cancelled"]), required=True)
@click.option(
    "--evidence", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True
)
def reconcile(run_id: str, outcome: str, evidence: Path) -> None:
    """按实际外部结果结算；证据须覆盖每个未知模型请求和工具操作。"""
    if evidence.stat().st_size > 1024 * 1024:
        raise click.ClickException("证据文件过大。")
    payload = json.loads(evidence.read_text(encoding="utf-8"))
    with open_cli_services(migrate=False) as services:
        try:
            services.execution_repo.reconcile(run_id, outcome=outcome, evidence=payload)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    click.echo("已保存核对结果和证据；未重放任何操作。")
