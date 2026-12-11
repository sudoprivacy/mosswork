"""Verify maintenance evidence using keys provisioned independently from the workers."""

from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field

from octop.infra.db.repos.execution import ExecutionConflict, ExecutionRepo, wire

Identity = Annotated[str, Field(min_length=1, max_length=256)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Challenge(Evidence):
    cluster: Identity
    recovery_id: Identity
    agent_id: Identity
    user_id: int
    instance_id: int
    source_node: Identity
    source_boot: Identity
    source_version: int
    target_node: Identity
    frozen_at: int


class Restore(Evidence):
    kind: Literal["restored-snapshot-v1"]
    challenge: Challenge
    target_machine: Identity
    target_boot: Identity
    volume_name: Annotated[str, Field(pattern=r"^mosswork_workspace_[0-9a-f]{24}$")]
    volume_agent_label: Identity
    snapshot_id: Identity
    checkpoint_id: Identity
    snapshot_at: int
    verified_at: int
    archive_manifest_sha256: Digest
    restored_manifest_sha256: Digest
    consistency: Literal["volume-memory-and-checkpoint"]


class Isolation(Evidence):
    kind: Literal["external-isolation-v1"]
    cluster: Identity
    node: Identity
    machine: Identity
    incarnation: Identity
    container_id: Identity
    event_id: Identity
    verified_at: int
    isolation: Literal["powered-off-restart-inhibited", "host-destroyed"]


class Signed(Evidence):
    payload: dict[str, Any]
    signature: str


def verify_certificate(
    repo: ExecutionRepo, certificate: Path
) -> tuple[Signed, Restore | Isolation]:
    path = os.environ.get("MOSSWORK_RECOVERY_TRUST_FILE")
    if not path:
        raise ExecutionConflict("recovery_authority_required")
    trust = json.loads(Path(path).read_bytes())
    signed = Signed.model_validate_json(certificate.read_bytes())
    proof = (
        Restore.model_validate(signed.payload)
        if signed.payload.get("kind") == "restored-snapshot-v1"
        else Isolation.model_validate(signed.payload)
    )
    if isinstance(proof, Restore):
        node, machine, cluster = (
            proof.challenge.target_node,
            proof.target_machine,
            proof.challenge.cluster,
        )
        if (
            proof.volume_agent_label != proof.challenge.agent_id
            or proof.archive_manifest_sha256 != proof.restored_manifest_sha256
            or not 0 < proof.snapshot_at <= proof.verified_at
        ):
            raise ExecutionConflict("recovery_evidence_invalid")
    else:
        node, machine, cluster = proof.node, proof.machine, proof.cluster
    with repo.db.connect() as conn:
        identity = conn.execute(
            "SELECT value FROM settings WHERE key='execution.cluster_id'"
        ).fetchone()
    if (
        not identity
        or identity[0] != cluster
        or trust.get("cluster") != cluster
        or trust.get("machines", {}).get(node) != machine
    ):
        raise ExecutionConflict("recovery_identity_conflict")
    try:
        authority = Ed25519PublicKey.from_public_bytes(
            base64.b64decode(trust["keys"][proof.kind], validate=True)
        )
        authority.verify(
            base64.b64decode(signed.signature, validate=True), wire(signed.payload).encode()
        )
    except (InvalidSignature, ValueError, KeyError, TypeError) as exc:
        raise ExecutionConflict("recovery_signature_invalid") from exc
    return signed, proof


def apply_certificate(repo: ExecutionRepo, certificate: Path) -> dict[str, Any]:
    signed, proof = verify_certificate(repo, certificate)
    if isinstance(proof, Restore):
        version = repo.activate_restored_workspace(proof.model_dump(), wire(signed.model_dump()))
        return {"recovery_id": proof.challenge.recovery_id, "version": version}
    now = int(time.time())
    if not now - 900 <= proof.verified_at <= now:
        raise ExecutionConflict("recovery_evidence_expired")
    node = repo.node(proof.node)
    if not node or (node["role"], node["container_id"], node["incarnation"]) != (
        "worker",
        proof.container_id,
        proof.incarnation,
    ):
        raise ExecutionConflict("executor_stop_unconfirmed")
    repo.record_stop(
        proof.node,
        proof.incarnation,
        {
            "source": proof.kind,
            "certificate": signed.model_dump(),
            "container_id": proof.container_id,
            "running": False,
            "finished_at": proof.verified_at,
            "sandboxes": [
                item["container_name"] for item in repo.sandboxes(proof.node, proof.incarnation)
            ],
        },
        quarantine=True,
    )
    return {"node": proof.node, "quarantined": True, "event_id": proof.event_id}
