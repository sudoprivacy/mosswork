"""Standalone phone verification codes stored in the product database."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any, Literal

from octop.infra.auth.sms_delivery import (
    SmsSender,
    SmsVerificationSettings,
    get_sms_sender,
    load_sms_config,
)
from octop.infra.credits.billing import for_update
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.identity.phone_auth import normalize_phone

Purpose = Literal["login", "event_claim"]


def remaining_sms_cooldown(conn: Any, phone: str, now: int, cooldown_seconds: int) -> int:
    latest = conn.execute(
        "SELECT sent_at FROM phone_sms_sends WHERE phone = ? AND status IN ('pending', 'ok') "
        "ORDER BY sent_at DESC LIMIT 1",
        (phone,),
    ).fetchone()
    if latest is None:
        return 0
    return max(0, int(latest["sent_at"]) + cooldown_seconds - now)


def hash_code(code: str, secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"), f"phone-code:{code}".encode(), hashlib.sha256
    ).hexdigest()


class PhoneSmsService:
    def __init__(
        self,
        db: DatabasePool,
        *,
        secret: str,
        sender: SmsSender,
        verification: SmsVerificationSettings | None = None,
    ) -> None:
        self._db = db
        self._secret = secret
        self._sender = sender
        self._verification = verification or SmsVerificationSettings()

    @classmethod
    def from_services(cls, services: Any) -> PhoneSmsService:
        config = load_sms_config(services.settings_repo, services.secret_repo)
        raw = services.secret_repo.get_or_create("sms.code_hmac", lambda: secrets.token_bytes(32))
        return cls(
            services.db,
            secret=raw.hex(),
            sender=get_sms_sender(config),
            verification=config.verification,
        )

    def send_code(
        self,
        phone_raw: object,
        purpose: Purpose,
        *,
        client_ip: str,
        campaign_id: int | None = None,
        now: int | None = None,
        code_factory: Any | None = None,
    ) -> dict[str, int]:
        phone = normalize_phone(phone_raw)
        if phone is None:
            raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "invalid phone", status=400)
        if purpose not in {"login", "event_claim"}:
            raise MossworkError(
                ErrorCode.IDENTITY_REQUEST_INVALID, "invalid sms purpose", status=422
            )
        ts = now if now is not None else now_ts()
        code = str(
            code_factory() if code_factory is not None else f"{secrets.randbelow(1_000_000):06d}"
        )
        digest = hash_code(code, self._secret)
        ttl_seconds = self._verification.validity_minutes * 60
        expires = ts + ttl_seconds
        with self._db.transaction() as conn:
            send_id = self._reserve(
                conn, phone, purpose, digest, ts, expires, client_ip or "", campaign_id
            )
        try:
            self._sender.send(phone, code)
        except MossworkError:
            self._mark_send(send_id, "failed")
            self._rollback_reservation(phone, purpose, digest)
            raise
        except Exception as exc:
            self._mark_send(send_id, "failed")
            self._rollback_reservation(phone, purpose, digest)
            raise MossworkError(ErrorCode.SMS_DELIVERY_FAILED, "sms delivery failed") from exc
        self._mark_send(send_id, "ok")
        return {"next_send_in": self._verification.cooldown_seconds, "expires_in": ttl_seconds}

    def verify(
        self, phone_raw: object, purpose: Purpose, code: str, *, now: int | None = None
    ) -> str:
        phone = normalize_phone(phone_raw)
        if phone is None or not (isinstance(code, str) and code.isdigit() and len(code) == 6):
            raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "invalid phone code", status=400)
        ts = now if now is not None else now_ts()
        digest = hash_code(code, self._secret)
        outcome = "ok"
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT code_hash, expires_at, attempts FROM phone_sms_codes WHERE phone = ? AND purpose = ?"
                + for_update(self._db.dialect),
                (phone, purpose),
            ).fetchone()
            if row is None:
                outcome = "missing"
            elif int(row["expires_at"]) <= ts:
                conn.execute(
                    "DELETE FROM phone_sms_codes WHERE phone = ? AND purpose = ?",
                    (phone, purpose),
                )
                outcome = "missing"
            elif int(row["attempts"]) >= self._verification.max_attempts:
                conn.execute(
                    "DELETE FROM phone_sms_codes WHERE phone = ? AND purpose = ?",
                    (phone, purpose),
                )
                outcome = "locked"
            elif not hmac.compare_digest(digest, str(row["code_hash"])):
                attempts = int(row["attempts"]) + 1
                if attempts >= self._verification.max_attempts:
                    conn.execute(
                        "DELETE FROM phone_sms_codes WHERE phone = ? AND purpose = ?",
                        (phone, purpose),
                    )
                    outcome = "locked"
                else:
                    conn.execute(
                        "UPDATE phone_sms_codes SET attempts = ? WHERE phone = ? AND purpose = ?",
                        (attempts, phone, purpose),
                    )
                    outcome = "bad"
            else:
                conn.execute(
                    "DELETE FROM phone_sms_codes WHERE phone = ? AND purpose = ?",
                    (phone, purpose),
                )
        if outcome == "locked":
            raise MossworkError(ErrorCode.SMS_RATE_LIMITED, "too many attempts", status=429)
        if outcome != "ok":
            raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "invalid phone code", status=400)
        return phone

    def _reserve(
        self,
        conn: Any,
        phone: str,
        purpose: str,
        digest: str,
        now: int,
        expires: int,
        client_ip: str,
        campaign_id: int | None,
    ) -> int:
        if self._db.dialect == "postgresql":
            # Serialize checks even before a phone has its first code row.
            conn.execute("SELECT pg_advisory_xact_lock(17430, hashtext(?))", (phone,))
            if client_ip:
                conn.execute("SELECT pg_advisory_xact_lock(17431, hashtext(?))", (client_ip,))
        remaining = remaining_sms_cooldown(conn, phone, now, self._verification.cooldown_seconds)
        if remaining:
            raise MossworkError(
                ErrorCode.SMS_RATE_LIMITED,
                "sms resend cooldown",
                status=429,
                details={"retry_after_seconds": remaining},
            )
        sends = conn.execute(
            """
            SELECT COUNT(*) AS n FROM phone_sms_sends
            WHERE phone = ? AND sent_at >= ? AND status IN ('ok', 'pending')
            """,
            (phone, now - 3600),
        ).fetchone()
        if int(sends["n"]) >= self._verification.phone_hourly_limit:
            raise MossworkError(ErrorCode.SMS_RATE_LIMITED, "sms hourly limit", status=429)
        if client_ip:
            ip_sends = conn.execute(
                """
                SELECT COUNT(*) AS n FROM phone_sms_sends
                WHERE client_ip = ? AND sent_at >= ? AND status IN ('ok', 'pending')
                """,
                (client_ip, now - 3600),
            ).fetchone()
            if int(ip_sends["n"]) >= self._verification.ip_hourly_limit:
                raise MossworkError(ErrorCode.SMS_RATE_LIMITED, "sms ip limit", status=429)
        conn.execute(
            """
            INSERT INTO phone_sms_codes(phone, purpose, code_hash, created_at, expires_at, attempts)
            VALUES (?, ?, ?, ?, ?, 0)
            ON CONFLICT(phone, purpose) DO UPDATE SET
              code_hash = excluded.code_hash,
              created_at = excluded.created_at,
              expires_at = excluded.expires_at,
              attempts = 0
            """,
            (phone, purpose, digest, now, expires),
        )
        row = conn.execute(
            """
            INSERT INTO phone_sms_sends(phone, purpose, client_ip, sent_at, status, campaign_id)
            VALUES (?, ?, ?, ?, 'pending', ?)
            RETURNING id
            """,
            (phone, purpose, client_ip, now, campaign_id),
        ).fetchone()
        assert row is not None
        return int(row["id"])

    def _mark_send(self, send_id: int, status: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE phone_sms_sends SET status = ? WHERE id = ?",
                (status, send_id),
            )

    def _rollback_reservation(self, phone: str, purpose: str, digest: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM phone_sms_codes WHERE phone = ? AND purpose = ? AND code_hash = ?",
                (phone, purpose, digest),
            )
