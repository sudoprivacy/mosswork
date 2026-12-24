"""The dashboard signs only an authenticated, single-use approval."""

import asyncio
import hashlib
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from octop.infra.native_host.chat import AcpChat
from octop.infra.native_host.operation_review import OperationReview, operation_review


@pytest.fixture
def identities(tmp_path):
    machine, owner = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "private-test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .serial_number(x509.random_serial_number())
        .public_key(machine.public_key())
        .not_valid_before(now - timedelta(seconds=10))
        .not_valid_after(now + timedelta(days=1))
        .sign(machine, hashes.SHA256())
    )
    (tmp_path / "server.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private = tmp_path / "client-key.pem"
    private.write_bytes(
        owner.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    private.chmod(0o600)

    def sign(**updates):
        return jwt.encode(
            {
                "iss": "nexus-vault",
                "aud": "vault-owner",
                "jti": "f" * 64,
                "iat": int(time.time()),
                "exp": int(time.time()) + 90,
                "owner": 7,
                "agent": "d" * 32,
                "placement": "a" * 64,
                "session": "native",
                "details": {"machine": "test", "operation": "pause"},
                **updates,
            },
            machine,
            algorithm="ES256",
        )

    return OperationReview(tmp_path, 7, "d" * 32, "a" * 64), sign, owner


@pytest.mark.parametrize(
    "mismatch",
    [
        {"agent": "b" * 32},
        {"session": "other"},
        {"owner": True},
        {"owner": 3},
        {"placement": None},
        {"exp": 1},
        {"aud": "invalid"},
        {"jti": "bad"},
    ],
)
async def test_mismatches_fail_before_interaction(identities, mismatch):
    ops, sign, _ = identities
    prompt = AsyncMock(return_value=True)
    assert await ops.review("native", sign(**mismatch), prompt) is None
    prompt.assert_not_awaited()


async def test_approval_binds_exact_signed_preview(identities):
    ops, sign, owner = identities
    token = sign()
    receipt = await ops.review("native", token, AsyncMock(return_value=True))
    claims = jwt.decode(receipt, owner.public_key(), algorithms=["ES256"], audience="nexus-vault")
    assert claims["decision"] == "allow_once"
    assert claims["jti"] == hashlib.sha256(token.encode()).hexdigest()
    assert await ops.review("native", token, AsyncMock(return_value=False)) is None

    async def rotate(_):
        (ops.directory / "server.pem").unlink()
        return True

    assert await ops.review("native", token, rotate) is None


@pytest.mark.parametrize("choice", ["allow_always", "reject_once", None, "cancel", "allow_once"])
async def test_acp_vault_permission_is_one_time_only(identities, choice):
    ops, sign, _ = identities
    chat = Mock(spec=AcpChat)
    chat._session_id = "native"
    chat._prompting, chat._invalid = True, False
    chat._stop = asyncio.Event()

    async def decide(*args):
        if choice == "cancel":
            chat._stop.set()
            return "allow_once"
        return choice

    chat._review = decide
    chat._operations = ops
    request = {
        "sessionId": "native",
        "toolCall": {
            "title": "vault_use",
            "rawInput": {},
            "_meta": {"sudocode": {"vaultApproval": {"version": 1, "challenge": sign()}}},
        },
        "options": [{"kind": kind, "optionId": kind} for kind in ("allow_once", "reject_once")],
    }
    result = await AcpChat._permission(chat, request)
    assert ("_meta" in result) == (choice == "allow_once")
    request["options"].append({"kind": "allow_always", "optionId": "persist"})
    assert await AcpChat._permission(chat, request) == {"outcome": {"outcome": "cancelled"}}


def test_wrong_engine_no_keys_or_relative_trust_root(monkeypatch):
    monkeypatch.delenv("MOSSWORK_VAULT_REVIEW_KEYS", raising=False)
    assert operation_review("sudocode", 7, "a" * 32, "x") is None
    monkeypatch.setenv("MOSSWORK_VAULT_REVIEW_KEYS", "relative")
    assert operation_review("sudocode", 7, "a" * 32, "x") is None
    monkeypatch.setenv("MOSSWORK_VAULT_REVIEW_KEYS", "/tmp")
    assert operation_review("deepagent", 7, "a" * 32, "x") is None
    assert operation_review("sudocode", 7, "../other", "x") is None
