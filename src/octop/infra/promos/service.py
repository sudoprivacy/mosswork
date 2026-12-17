"""Campaign, voucher claim, and redeem transactions."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import secrets
import time
import zipfile
from typing import Any
from urllib.parse import urlencode

import segno

from octop.infra.auth.phone_sms import remaining_sms_cooldown
from octop.infra.auth.sms_delivery import load_sms_verification
from octop.infra.credits.billing import for_update, format_cny, grant_credit, lookup_exact_pricing
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.credit_usage import is_external_event_user
from octop.infra.db.repos.promo_agent_jobs import PromoAgentJobRepo
from octop.infra.db.repos.settings import SettingsRepo
from octop.infra.db.repos.user_roles import UserRoleRepo, UserRoleRow
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.identity.phone_auth import normalize_phone
from octop.infra.users.permissions import CAMPAIGN_PERMISSION_KEYS
from octop.infra.utils.ulid import new_ulid

_QR_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
EXTERNAL_EVENT_ROLE = "external_event_user"
logger = logging.getLogger(__name__)


def _require_event_account(conn: Any, user_id: int) -> None:
    if not is_external_event_user(conn, user_id):
        raise MossworkError(ErrorCode.FORBIDDEN, "event account required", status=403)


def allow_direct_code_redeem() -> bool:
    """Plaintext voucher_code may redeem an unclaimed card in one step.

    Default is on so existing hand-entry keeps working. Set
    ``MOSSWORK_PROMO_ALLOW_DIRECT_CODE_REDEEM=0`` to require a claim first.
    Claimed cards can still be redeemed by their owner.
    """
    raw = os.environ.get("MOSSWORK_PROMO_ALLOW_DIRECT_CODE_REDEEM", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def mask_phone(phone: str | None) -> str | None:
    if phone is None:
        return None
    text = str(phone).strip()
    if not text:
        return None
    if len(text) < 7:
        return "*" * len(text)
    return f"{text[:3]}****{text[-4:]}"


_HANDOFF_TTL = 300


def _token(size: int, alphabet: str) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(size))


def _audit(
    conn: Any, now: int, actor: str, action: str, target: str, payload: dict[str, Any]
) -> None:
    conn.execute(
        "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
        (now, actor, action, target, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
    )


class PromoService:
    def __init__(self, db: DatabasePool, *, base_url: str = "") -> None:
        self._db = db
        self._base_url = base_url.rstrip("/")
        self._users = UserRepo(db)

    def grant_roles(self, allowed: set[str] | None) -> list[dict[str, str]]:
        grantable = (
            CAMPAIGN_PERMISSION_KEYS if allowed is None else CAMPAIGN_PERMISSION_KEYS & allowed
        )
        return [
            {"value": role.user_role_id, "label": role.user_role_name}
            for role in UserRoleRepo(self._db).list_all()
            if role.can_grant_on_claim(grantable)
        ]

    def _grant_role(
        self, conn: Any, role_id: object, allowed: set[str] | None = None
    ) -> UserRoleRow:
        role = UserRoleRepo(self._db).lock_template(
            conn, str(role_id or EXTERNAL_EVENT_ROLE), shared=True
        )
        grantable = (
            CAMPAIGN_PERMISSION_KEYS if allowed is None else CAMPAIGN_PERMISSION_KEYS & allowed
        )
        if role is None or not role.can_grant_on_claim(grantable):
            raise MossworkError.localized(ErrorCode.PROMO_ROLE_INVALID)
        return role

    def create_campaign(
        self,
        actor_id: int,
        body: dict[str, Any],
        *,
        now: int | None = None,
        allowed_permissions: set[str] | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        slug = str(body["slug"]).strip()
        name = str(body["name"]).strip()
        if not slug or not name:
            raise MossworkError(ErrorCode.FORBIDDEN, "slug and name are required", status=400)
        amount = int(body["amount_micro_cny"])
        auto = 1 if body.get("auto_redeem_on_claim", True) else 0
        billing = 1 if body.get("require_credit_billing", True) else 0
        refs = list(body.get("grant_model_refs") or [])
        status = str(body.get("status") or "draft")
        with self._db.transaction() as conn:
            role = self._grant_role(
                conn, body.get("grant_role_id"), allowed_permissions
            ).user_role_id
            _validate_campaign(conn, status, refs, body.get("starts_at"), body.get("ends_at"), ts)
            row = conn.execute(
                """
                INSERT INTO promo_campaigns(
                  slug, name, subtitle, amount_micro_cny, valid_days, grant_model_refs_json,
                  grant_role_id, max_claims_per_user, auto_redeem_on_claim, require_credit_billing,
                  status, starts_at, ends_at, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (
                    slug,
                    name,
                    body.get("subtitle"),
                    amount,
                    int(body.get("valid_days") or 365),
                    json.dumps(refs, ensure_ascii=False),
                    role,
                    int(body.get("max_claims_per_user") or 1),
                    auto,
                    billing,
                    status,
                    body.get("starts_at"),
                    body.get("ends_at"),
                    actor_id,
                    ts,
                    ts,
                ),
            ).fetchone()
            assert row is not None
            if body.get("default_daily_cap_micro_cny") is not None:
                conn.execute(
                    "UPDATE promo_campaigns SET default_daily_cap_micro_cny=? WHERE id=?",
                    (body["default_daily_cap_micro_cny"], row["id"]),
                )
            _audit(conn, ts, str(actor_id), "promo.campaign.create", slug, {"id": int(row["id"])})
        return self.campaign_detail(int(row["id"]), now=ts)

    def update_campaign(
        self,
        campaign_id: int,
        body: dict[str, Any],
        *,
        actor_id: int,
        allowed_permissions: set[str] | None = None,
    ) -> dict[str, Any]:
        if "grant_role_id" in body:
            body = dict(body)
            body["grant_role_id"] = body.get("grant_role_id") or EXTERNAL_EVENT_ROLE
        ts = now_ts()
        sets: list[str] = []
        params: list[Any] = []
        mapping = {
            "name": "name",
            "subtitle": "subtitle",
            "status": "status",
            "starts_at": "starts_at",
            "ends_at": "ends_at",
            "grant_role_id": "grant_role_id",
            "default_daily_cap_micro_cny": "default_daily_cap_micro_cny",
        }
        for key, column in mapping.items():
            if key in body:
                sets.append(f"{column} = ?")
                params.append(body[key])
        if "grant_model_refs" in body:
            sets.append("grant_model_refs_json = ?")
            params.append(json.dumps(list(body["grant_model_refs"]), ensure_ascii=False))
        if "auto_redeem_on_claim" in body:
            sets.append("auto_redeem_on_claim = ?")
            params.append(1 if body["auto_redeem_on_claim"] else 0)
        if "max_claims_per_user" in body:
            sets.append("max_claims_per_user = ?")
            params.append(int(body["max_claims_per_user"]))
        if not sets:
            return self.campaign_detail(campaign_id)
        sets.append("updated_at = ?")
        params.extend([ts, campaign_id])
        with self._db.transaction() as conn:
            previous = self._lock_campaign(conn, campaign_id)
            self._grant_role(
                conn, body.get("grant_role_id", previous["grant_role_id"]), allowed_permissions
            )
            status = body.get("status", previous["status"])
            starts = body.get("starts_at", previous["starts_at"])
            ends = body.get("ends_at", previous["ends_at"])
            if _campaign_ended(previous, ts) and (
                status != previous["status"] and status != "ended" or ends != previous["ends_at"]
            ):
                raise MossworkError(ErrorCode.CAMPAIGN_INACTIVE, "campaign has ended")
            refs = body.get("grant_model_refs", json.loads(previous["grant_model_refs_json"]))
            _validate_campaign(conn, status, refs, starts, ends, ts)
            updated = conn.execute(
                f"UPDATE promo_campaigns SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            if updated.rowcount != 1:
                raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
            if status == "ended" or (ends is not None and ends <= ts):
                conn.execute(
                    "UPDATE promo_vouchers SET status = 'expired' "
                    "WHERE campaign_id = ? AND status IN ('unclaimed', 'claimed')",
                    (campaign_id,),
                )
            _audit(conn, ts, str(actor_id), "promo.campaign.update", str(campaign_id), body)
        return self.campaign_detail(campaign_id)

    def list_campaigns(self) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute("SELECT id FROM promo_campaigns ORDER BY id DESC").fetchall()
        return [self.campaign_detail(int(row["id"])) for row in rows]

    def campaign_detail(self, campaign_id: int, *, now: int | None = None) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM promo_campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
            counts = dict.fromkeys(("unclaimed", "claimed", "redeemed", "expired", "revoked"), 0)
            for group in conn.execute(
                "SELECT status, COUNT(*) AS n FROM promo_vouchers WHERE campaign_id = ? GROUP BY status",
                (campaign_id,),
            ):
                counts[group["status"]] = int(group["n"])
            consumed = conn.execute(
                """
                SELECT COALESCE(SUM(-delta_micro_cny), 0) AS total
                FROM credit_ledger
                WHERE campaign_id = ? AND kind = 'consume' AND delta_micro_cny < 0
                """,
                (campaign_id,),
            ).fetchone()
        payload = _campaign_json(row)
        if _campaign_ended(row, ts):
            payload["status"] = "ended"
            counts["expired"] += counts["unclaimed"] + counts["claimed"]
            counts["unclaimed"] = counts["claimed"] = 0
        payload["counts"] = counts
        payload["consumed_micro_cny"] = int(consumed["total"])
        payload["consumed_cny"] = format_cny(int(consumed["total"]))
        return payload

    def issue_batch(
        self,
        campaign_id: int,
        *,
        count: int,
        batch_no: str,
        code_prefix: str,
        actor_id: int,
        allowed_permissions: set[str] | None = None,
    ) -> dict[str, Any]:
        if not 1 <= count <= 5000:
            raise MossworkError(ErrorCode.FORBIDDEN, "count must be between 1 and 5000", status=400)
        prefix = code_prefix.strip().upper()
        ts = now_ts()
        codes: list[str] = []
        with self._db.transaction() as conn:
            campaign = self._lock_campaign(conn, campaign_id)
            if _campaign_ended(campaign, ts):
                raise MossworkError(ErrorCode.CAMPAIGN_INACTIVE, "campaign ended")
            self._grant_role(conn, campaign["grant_role_id"], allowed_permissions)
            for seq in range(1, count + 1):
                qr_token, voucher_code = self._unique_pair(conn, prefix)
                conn.execute(
                    """
                    INSERT INTO promo_vouchers(
                      campaign_id, batch_no, qr_token, voucher_code, status, created_at
                    ) VALUES (?, ?, ?, ?, 'unclaimed', ?)
                    """,
                    (campaign_id, batch_no, qr_token, voucher_code, ts),
                )
                codes.append(voucher_code)
                del seq
            _audit(
                conn,
                ts,
                str(actor_id),
                "promo.vouchers.batch",
                str(campaign_id),
                {"batch_no": batch_no, "count": count},
            )
        return {"batch_no": batch_no, "count": len(codes), "voucher_codes": codes}

    def list_vouchers(self, campaign_id: int, *, limit: int = 200) -> list[dict[str, Any]]:
        items, _ = self.voucher_page(campaign_id, page=1, page_size=limit)
        return items

    def voucher_page(
        self, campaign_id: int, *, page: int, page_size: int
    ) -> tuple[list[dict[str, Any]], int]:
        bounded = min(500, max(1, page_size))
        offset = (max(1, page) - 1) * bounded
        now = now_ts()
        with self._db.connect() as conn:
            campaign = conn.execute(
                """SELECT status, ends_at,
                          (SELECT COUNT(*) FROM promo_vouchers WHERE campaign_id = c.id) AS total
                   FROM promo_campaigns c WHERE id = ?""",
                (campaign_id,),
            ).fetchone()
            if campaign is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
            rows = conn.execute(
                """
                SELECT v.id, batch_no, voucher_code, status, claimed_by_user_id,
                       claimed_at, redeemed_at, COALESCE(NULLIF(u.display_name, ''), u.username) AS user_name,
                       COALESCE(u.phone, v.claimed_phone) AS user_phone
                FROM promo_vouchers v LEFT JOIN users u ON u.id = v.claimed_by_user_id
                WHERE campaign_id = ?
                ORDER BY v.id DESC
                LIMIT ? OFFSET ?
                """,
                (campaign_id, bounded, offset),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "batch_no": str(row["batch_no"]),
                "voucher_code": str(row["voucher_code"]),
                "status": _voucher_status(row["status"], campaign, now),
                "claimed_by_user_id": row["claimed_by_user_id"],
                "user_name": row["user_name"],
                "user_phone": row["user_phone"],
                "claimed_at": row["claimed_at"],
                "redeemed_at": row["redeemed_at"],
            }
            for row in rows
        ], int(campaign["total"])

    def lookup_voucher(self, query: str) -> dict[str, Any]:
        raw = query.strip()
        if not raw:
            raise MossworkError(ErrorCode.VOUCHER_NOT_FOUND, "voucher not found")
        with self._db.connect() as conn:
            row = conn.execute(
                """
                SELECT v.id, v.voucher_code, v.status, v.claimed_at, v.redeemed_at,
                       c.id AS campaign_id, c.slug, c.name, c.status AS campaign_status,
                       c.ends_at, u.phone
                FROM promo_vouchers v
                JOIN promo_campaigns c ON c.id = v.campaign_id
                LEFT JOIN users u ON u.id = v.claimed_by_user_id
                WHERE v.voucher_code = ? OR v.qr_token = ?
                """,
                (raw.upper(), raw),
            ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.VOUCHER_NOT_FOUND, "voucher not found")
        return {
            "id": int(row["id"]),
            "voucher_code": str(row["voucher_code"]),
            "campaign_id": int(row["campaign_id"]),
            "campaign_slug": str(row["slug"]),
            "campaign_name": str(row["name"]),
            "status": _voucher_status(
                row["status"],
                {"status": row["campaign_status"], "ends_at": row["ends_at"]},
                now_ts(),
            ),
            "claimed_phone_masked": mask_phone(None if row["phone"] is None else str(row["phone"])),
            "claimed_at": row["claimed_at"],
            "redeemed_at": row["redeemed_at"],
        }

    def export_rows(self, campaign_id: int, batch_no: str | None = None) -> list[dict[str, str]]:
        sql = "SELECT * FROM promo_vouchers WHERE campaign_id = ?"
        params: list[Any] = [campaign_id]
        if batch_no:
            sql += " AND batch_no = ?"
            params.append(batch_no)
        sql += " ORDER BY id ASC"
        with self._db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        exported: list[dict[str, str]] = []
        for index, row in enumerate(rows, start=1):
            exported.append(
                {
                    "seq": f"{index:04d}",
                    "batch_no": str(row["batch_no"]),
                    "qr_url": self.qr_url(str(row["qr_token"])),
                    "voucher_code": str(row["voucher_code"]),
                    "qr_token": str(row["qr_token"]),
                }
            )
        return exported

    def export_csv(self, campaign_id: int, batch_no: str | None = None) -> bytes:
        return _voucher_csv(self.export_rows(campaign_id, batch_no))

    def export_zip(self, campaign_id: int, batch_no: str | None = None) -> bytes:
        rows = self.export_rows(campaign_id, batch_no)
        blob = io.BytesIO()
        with zipfile.ZipFile(blob, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for row in rows:
                batch = "".join(c if c.isalnum() or c in "-_" else "_" for c in row["batch_no"])
                name = f"{row['seq']}_{batch}.png"
                archive.writestr(name, _qr_png(row["qr_url"]))
        return blob.getvalue()

    def voucher_png(self, voucher_id: int) -> bytes:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT qr_token FROM promo_vouchers WHERE id = ?", (voucher_id,)
            ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.VOUCHER_NOT_FOUND, "voucher not found")
        return _qr_png(self.qr_url(str(row["qr_token"])))

    def revoke(self, voucher_id: int, *, actor_id: int, note: str | None = None) -> dict[str, Any]:
        ts = now_ts()
        with self._db.transaction() as conn:
            campaign, row = self._lock_card(conn, "id", voucher_id)
            status = _voucher_status(row["status"], campaign, ts)
            self._reject_dead(status)
            if status not in {"unclaimed", "claimed"}:
                raise MossworkError(
                    ErrorCode.VOUCHER_REVOKED,
                    "only unclaimed or claimed vouchers can be revoked",
                    status=409,
                )
            conn.execute(
                """
                UPDATE promo_vouchers
                SET status = 'revoked', revoked_at = ?, revoked_by = ?, note = ?
                WHERE id = ? AND status IN ('unclaimed', 'claimed')
                """,
                (ts, actor_id, note, voucher_id),
            )
            _audit(conn, ts, str(actor_id), "promo.voucher.revoke", str(voucher_id), {"note": note})
        return {"id": voucher_id, "status": "revoked"}

    def public_view(self, qr_token: str, *, now: int | None = None) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.connect() as conn:
            campaign = conn.execute(
                "SELECT c.*, v.status AS voucher_status FROM promo_vouchers v "
                "JOIN promo_campaigns c ON c.id = v.campaign_id WHERE v.qr_token = ?",
                (qr_token,),
            ).fetchone()
        if campaign is None:
            raise MossworkError(ErrorCode.VOUCHER_NOT_FOUND, "voucher not found")
        status = _voucher_status(campaign["voucher_status"], campaign, ts)
        open_for_claim = _campaign_open(campaign, ts) and status == "unclaimed"
        return {
            "campaign": _campaign_public(campaign, ts),
            "voucher": {
                "status": status,
                "can_claim": open_for_claim,
                "can_recover": status == "redeemed"
                or (status == "claimed" and _campaign_open(campaign, ts)),
            },
        }

    def claim(
        self,
        *,
        qr_token: str,
        phone: str,
        display_name: str | None,
        browser_secret: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        normalized = normalize_phone(phone)
        if normalized is None:
            raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "invalid phone", status=400)
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            started = time.perf_counter()
            campaign, voucher = self._lock_card(conn, "qr_token", qr_token, shared_campaign=True)
            locked = time.perf_counter()
            result = self._claim_locked(
                conn,
                voucher=voucher,
                campaign=campaign,
                phone=normalized,
                display_name=display_name,
                browser_secret=browser_secret,
                now=ts,
            )
            if result["is_new_user"] or result["auto_redeemed"]:
                PromoAgentJobRepo.enqueue(conn, result["user_id"], ts)
        logger.info(
            "Voucher transaction user_id=%d previous_status=%s lock_lookup_ms=%.0f write_commit_ms=%.0f",
            result["user_id"],
            voucher["status"],
            (locked - started) * 1000,
            (time.perf_counter() - locked) * 1000,
        )
        return result

    def redeem(
        self, *, user_id: int, voucher_code: str, phone: str | None, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            _require_event_account(conn, user_id)
            campaign, voucher = self._lock_card(conn, "voucher_code", voucher_code.strip().upper())
            status = _voucher_status(voucher["status"], campaign, ts)
            self._reject_dead(status)
            if status == "redeemed":
                raise MossworkError(ErrorCode.VOUCHER_ALREADY_REDEEMED, "voucher already redeemed")
            owner = voucher["claimed_by_user_id"]
            if status == "claimed" and owner is not None and int(owner) != user_id:
                raise MossworkError(ErrorCode.VOUCHER_OWNER_MISMATCH, "voucher owner mismatch")
            if status == "unclaimed":
                if not allow_direct_code_redeem():
                    raise MossworkError(
                        ErrorCode.DIRECT_CODE_REDEEM_DISABLED,
                        "direct code redeem is disabled",
                    )
                if not _campaign_open(campaign, ts):
                    raise MossworkError(ErrorCode.CAMPAIGN_INACTIVE, "campaign inactive")
                self._assert_claim_limit(conn, campaign, user_id, exclude_voucher_id=None)
                user = conn.execute("SELECT phone FROM users WHERE id = ?", (user_id,)).fetchone()
                claimed_phone = phone or (str(user["phone"]) if user and user["phone"] else "")
                conn.execute(
                    """
                    UPDATE promo_vouchers
                    SET status = 'claimed', claimed_by_user_id = ?, claimed_phone = ?, claimed_at = ?
                    WHERE id = ? AND status = 'unclaimed'
                    """,
                    (user_id, claimed_phone, ts, int(voucher["id"])),
                )
            elif status == "claimed" and not _campaign_open(campaign, ts):
                raise MossworkError(ErrorCode.CAMPAIGN_INACTIVE, "campaign inactive")
            self._redeem_locked(
                conn, voucher_id=int(voucher["id"]), user_id=user_id, campaign=campaign, now=ts
            )
            _audit(
                conn,
                ts,
                str(user_id),
                "promo.voucher.redeem",
                str(voucher["voucher_code"]),
                {"campaign_id": int(campaign["id"])},
            )
        return {
            "voucher_code": str(voucher["voucher_code"]),
            "status": "redeemed",
            "amount_cny": format_cny(int(campaign["amount_micro_cny"])),
            "valid_days": int(campaign["valid_days"]),
        }

    def consume_handoff(
        self,
        token: str,
        *,
        browser_secret: str | None = None,
        current_user_id: int | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        cooldown = load_sms_verification(SettingsRepo(self._db)).cooldown_seconds
        with self._db.transaction() as conn:
            row = conn.execute(
                f"SELECT * FROM promo_handoff_tokens WHERE token_hash = ?{for_update(self._db.dialect)}",
                (digest,),
            ).fetchone()
            if row is None or row["consumed_at"] is not None or int(row["expires_at"]) <= ts:
                raise MossworkError(ErrorCode.HANDOFF_INVALID, "handoff token invalid")
            if browser_secret is not None:
                expected = row["browser_hash"]
                if not expected or not secrets.compare_digest(
                    str(expected), hashlib.sha256(browser_secret.encode()).hexdigest()
                ):
                    raise MossworkError(ErrorCode.HANDOFF_INVALID, "browser binding invalid")
                if current_user_id is not None and current_user_id != int(row["user_id"]):
                    raise MossworkError(
                        ErrorCode.FORBIDDEN,
                        "account switch requires confirmation",
                        status=409,
                        details={"reason": "confirm_account_switch"},
                    )
            # Prefilling another browser must not consume a browser-bound sign-in.
            # Older links carry only a one-use prefill token.
            if browser_secret is not None or not row["browser_hash"]:
                updated = conn.execute(
                    """
                    UPDATE promo_handoff_tokens
                    SET consumed_at = ?
                    WHERE token_hash = ? AND consumed_at IS NULL
                    """,
                    (ts, digest),
                )
                if updated.rowcount != 1:
                    raise MossworkError(ErrorCode.HANDOFF_INVALID, "handoff token invalid")
            card = conn.execute(
                "SELECT v.status AS voucher_status, c.status, c.ends_at FROM promo_vouchers v "
                "JOIN promo_campaigns c ON c.id = v.campaign_id WHERE voucher_code = ?",
                (row["voucher_code"],),
            ).fetchone()
            phone = str(row["phone"])
            next_send_in = remaining_sms_cooldown(conn, phone, ts, cooldown)
        return {
            "phone": phone,
            "next_send_in": next_send_in,
            "voucher_code": row["voucher_code"],
            "voucher_status": None
            if card is None
            else _voucher_status(card["voucher_status"], card, ts),
            "user_id": int(row["user_id"]),
        }

    def pending_count(self, user_id: int) -> int:
        now = now_ts()
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM promo_vouchers v JOIN promo_campaigns c ON c.id = v.campaign_id "
                "WHERE claimed_by_user_id = ? AND v.status = 'claimed' AND c.status = 'active' "
                "AND (c.starts_at IS NULL OR c.starts_at <= ?) AND (c.ends_at IS NULL OR c.ends_at > ?)",
                (user_id, now, now),
            ).fetchone()
        return int(row["n"])

    def qr_url(self, qr_token: str) -> str:
        path = f"/e/{qr_token}"
        return f"{self._base_url}{path}" if self._base_url else path

    def _claim_locked(
        self,
        conn: Any,
        *,
        voucher: Any,
        campaign: Any,
        phone: str,
        display_name: str | None,
        browser_secret: str | None,
        now: int,
    ) -> dict[str, Any]:
        status = _voucher_status(voucher["status"], campaign, now)
        self._reject_dead(status)
        auto_redeemed = False
        if status != "redeemed" and not _campaign_open(campaign, now):
            raise MossworkError(ErrorCode.CAMPAIGN_INACTIVE, "campaign inactive")
        if status in {"claimed", "redeemed"}:
            if str(voucher["claimed_phone"] or "") != phone:
                raise MossworkError(ErrorCode.VOUCHER_ALREADY_CLAIMED, "voucher already claimed")
            user_id = int(voucher["claimed_by_user_id"])
            is_new = False
            _require_event_account(conn, user_id)
            user = conn.execute("SELECT disabled FROM users WHERE id = ?", (user_id,)).fetchone()
            if user["disabled"]:
                raise MossworkError(ErrorCode.USER_DISABLED, "user disabled")
        else:
            user_id, is_new = self._user_for_phone(
                conn,
                phone=phone,
                display_name=display_name,
                role=str(voucher["grant_role_id"] or EXTERNAL_EVENT_ROLE),
                now=now,
            )
            self._assert_claim_limit(conn, campaign, user_id, exclude_voucher_id=int(voucher["id"]))
            updated = conn.execute(
                """
                UPDATE promo_vouchers
                SET status = 'claimed', claimed_by_user_id = ?, claimed_phone = ?, claimed_at = ?
                WHERE id = ? AND status = 'unclaimed'
                """,
                (user_id, phone, now, int(voucher["id"])),
            )
            if updated.rowcount != 1:
                raise MossworkError(ErrorCode.VOUCHER_ALREADY_CLAIMED, "voucher already claimed")
            status = "claimed"
            if (
                is_new
                and not int(campaign["auto_redeem_on_claim"])
                and int(campaign["require_credit_billing"])
            ):
                _upsert_policy(conn, user_id, "credit_billing", "1", now)
            if int(campaign["auto_redeem_on_claim"]):
                self._redeem_locked(
                    conn,
                    voucher_id=int(voucher["id"]),
                    user_id=user_id,
                    campaign=campaign,
                    now=now,
                )
                status = "redeemed"
                auto_redeemed = True
            _audit(
                conn,
                now,
                str(user_id),
                "promo.voucher.claim",
                str(voucher["voucher_code"]),
                {"campaign_id": int(campaign["id"]), "is_new_user": is_new},
            )
        handoff = self._issue_handoff(
            conn,
            user_id=user_id,
            phone=phone,
            voucher_code=str(voucher["voucher_code"]),
            browser_secret=browser_secret,
            now=now,
        )
        return {
            "voucher_code": str(voucher["voucher_code"]),
            "status": status,
            "auto_redeemed": auto_redeemed,
            "amount_cny": format_cny(int(campaign["amount_micro_cny"])),
            "valid_days": int(campaign["valid_days"]),
            "is_new_user": is_new,
            "user_id": user_id,
            "web_login_url": self._login_url(handoff),
        }

    def _redeem_locked(
        self, conn: Any, *, voucher_id: int, user_id: int, campaign: Any, now: int
    ) -> None:
        current = conn.execute(
            "SELECT status FROM promo_vouchers WHERE id = ?", (voucher_id,)
        ).fetchone()
        if current is None or current["status"] == "redeemed":
            return
        updated = conn.execute(
            """
            UPDATE promo_vouchers
            SET status = 'redeemed', redeemed_at = ?
            WHERE id = ? AND status = 'claimed'
            """,
            (now, voucher_id),
        )
        if updated.rowcount != 1:
            raise MossworkError(ErrorCode.VOUCHER_ALREADY_REDEEMED, "voucher already redeemed")
        grant_credit(
            conn,
            user_id=user_id,
            amount=int(campaign["amount_micro_cny"]),
            expires_at=now + int(campaign["valid_days"]) * 86400,
            source="voucher",
            kind="redeem",
            now=now,
            campaign_id=int(campaign["id"]),
            voucher_id=voucher_id,
            meta={"voucher_id": voucher_id},
        )
        cap = campaign["default_daily_cap_micro_cny"]
        if cap is not None:
            conn.execute(
                "UPDATE credit_accounts SET daily_cap_micro_cny=? WHERE user_id=? AND daily_cap_micro_cny IS NULL",
                (cap, user_id),
            )
        if int(campaign["require_credit_billing"]):
            _upsert_policy(conn, user_id, "credit_billing", "1", now)
        refs = json.loads(campaign["grant_model_refs_json"] or "[]")
        if isinstance(refs, list) and refs:
            _merge_model_access(conn, user_id, [str(ref) for ref in refs], now)

    def _user_for_phone(
        self,
        conn: Any,
        *,
        phone: str,
        display_name: str | None,
        role: str,
        now: int,
    ) -> tuple[int, bool]:
        if self._db.dialect == "postgresql":
            # The same new customer can claim vouchers in different campaigns at once.
            conn.execute("SELECT pg_advisory_xact_lock(17432, hashtext(?))", (phone,))
        existing = conn.execute(
            "SELECT id, disabled FROM users WHERE phone = ?", (phone,)
        ).fetchone()
        if existing is not None:
            if existing["disabled"]:
                raise MossworkError(ErrorCode.USER_DISABLED, "user disabled")
            _require_event_account(conn, int(existing["id"]))
            return int(existing["id"]), False
        template = self._grant_role(conn, role)
        username = f"u_{phone}"
        taken = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if taken is not None:
            username = f"u_{phone}_{_token(4, _CODE_ALPHABET).lower()}"
        user_id = self._users.create_in_transaction(
            conn,
            username=username,
            password_hash=None,
            role=role or EXTERNAL_EVENT_ROLE,
            display_name=display_name or f"手机用户{phone[-4:]}",
            locale="zh",
            phone=phone,
            permissions=template.permissions,
            role_name=template.user_role_name,
        )
        conn.execute("UPDATE users SET promo_registered = 1 WHERE id = ?", (user_id,))
        for name, value in template.policies:
            _upsert_policy(conn, user_id, name, value, now)
        return user_id, True

    def _assert_claim_limit(
        self, conn: Any, campaign: Any, user_id: int, *, exclude_voucher_id: int | None
    ) -> None:
        params: list[Any] = [int(campaign["id"]), user_id]
        sql = """
            SELECT COUNT(*) AS n FROM promo_vouchers
            WHERE campaign_id = ? AND claimed_by_user_id = ? AND status IN ('claimed', 'redeemed')
        """
        if exclude_voucher_id is not None:
            sql += " AND id <> ?"
            params.append(exclude_voucher_id)
        count = int(conn.execute(sql, params).fetchone()["n"])
        if count >= int(campaign["max_claims_per_user"]):
            raise MossworkError(
                ErrorCode.CAMPAIGN_CLAIM_LIMIT_REACHED,
                "campaign claim limit reached",
            )

    def _lock_card(
        self, conn: Any, column: str, value: str | int, *, shared_campaign: bool = False
    ) -> tuple[Any, Any]:
        if column not in {"qr_token", "voucher_code", "id"}:
            raise MossworkError(ErrorCode.INTERNAL_ERROR, "bad voucher lookup")
        owner = conn.execute(
            f"SELECT campaign_id FROM promo_vouchers WHERE {column} = ?", (value,)
        ).fetchone()
        if owner is None:
            raise MossworkError(ErrorCode.VOUCHER_NOT_FOUND, "voucher not found")
        campaign = self._lock_campaign(conn, int(owner["campaign_id"]), shared=shared_campaign)
        row = conn.execute(
            f"SELECT * FROM promo_vouchers WHERE {column} = ?{for_update(self._db.dialect)}",
            (value,),
        ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.VOUCHER_NOT_FOUND, "voucher not found")
        return campaign, row

    def _lock_campaign(self, conn: Any, campaign_id: int, *, shared: bool = False) -> Any:
        # QR claims serialize by voucher and normalized phone. A shared campaign lock
        # allows distinct claimants to proceed while still excluding edits and direct redemptions.
        lock = for_update(self._db.dialect)
        if shared and self._db.dialect == "postgresql":
            lock = " FOR SHARE"
        row = conn.execute(
            f"SELECT * FROM promo_campaigns WHERE id = ?{lock}",
            (campaign_id,),
        ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
        return row

    def _issue_handoff(
        self,
        conn: Any,
        *,
        user_id: int,
        phone: str,
        voucher_code: str,
        browser_secret: str | None,
        now: int,
    ) -> str:
        token = "ht_" + secrets.token_urlsafe(18)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        conn.execute(
            """
            INSERT INTO promo_handoff_tokens(
              token_hash, user_id, phone, voucher_code, created_at, expires_at, consumed_at, browser_hash
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                digest,
                user_id,
                phone,
                voucher_code,
                now,
                now + _HANDOFF_TTL,
                hashlib.sha256(browser_secret.encode()).hexdigest() if browser_secret else None,
            ),
        )
        return token

    def _login_url(self, handoff: str) -> str:
        query = urlencode({"handoff_token": handoff})
        path = f"/login?{query}"
        return f"{self._base_url}{path}" if self._base_url else path

    def _unique_pair(self, conn: Any, prefix: str) -> tuple[str, str]:
        for _ in range(8):
            qr_token = _token(16, _QR_ALPHABET)
            left = _token(4, _CODE_ALPHABET)
            right = _token(4, _CODE_ALPHABET)
            code = f"{prefix}-{left}-{right}" if prefix else f"{left}-{right}"
            clash = conn.execute(
                "SELECT 1 FROM promo_vouchers WHERE qr_token = ? OR voucher_code = ?",
                (qr_token, code),
            ).fetchone()
            if clash is None:
                return qr_token, code
        raise MossworkError(ErrorCode.INTERNAL_ERROR, "could not allocate voucher")

    @staticmethod
    def _reject_dead(status: str) -> None:
        if status == "expired":
            raise MossworkError(ErrorCode.VOUCHER_EXPIRED, "voucher expired")
        if status == "revoked":
            raise MossworkError(ErrorCode.VOUCHER_REVOKED, "voucher revoked")


def _voucher_csv(rows: list[dict[str, str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer, fieldnames=["seq", "batch_no", "qr_url", "voucher_code"], extrasaction="ignore"
    )
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def _qr_png(url: str) -> bytes:
    png = io.BytesIO()
    segno.make_qr(url, error="m").save(png, kind="png", scale=8)
    return png.getvalue()


def _validate_campaign(
    conn: Any, status: str, refs: list[str], starts: int | None, ends: int | None, now: int
) -> None:
    if starts is not None and ends is not None and ends <= starts:
        raise MossworkError(
            ErrorCode.IDENTITY_REQUEST_INVALID, "campaign end must follow start", status=422
        )
    if status == "active":
        for ref in refs:
            if ref.startswith("plugin:") or lookup_exact_pricing(conn, ref, now) is None:
                raise MossworkError(
                    ErrorCode.MODEL_PRICING_MISSING,
                    "campaign model has no active price",
                    status=422,
                    details={"model_ref": ref},
                )


def _campaign_ended(campaign: Any, now: int) -> bool:
    return campaign["status"] == "ended" or (
        campaign["ends_at"] is not None and now >= campaign["ends_at"]
    )


def _voucher_status(status: str, campaign: Any, now: int) -> str:
    return (
        "expired"
        if status in {"unclaimed", "claimed"} and _campaign_ended(campaign, now)
        else str(status)
    )


def _campaign_open(campaign: Any, now: int) -> bool:
    if str(campaign["status"]) != "active":
        return False
    if campaign["starts_at"] is not None and now < int(campaign["starts_at"]):
        return False
    return not _campaign_ended(campaign, now)


def _campaign_public(row: Any, now: int) -> dict[str, Any]:
    status = str(row["status"])
    if _campaign_ended(row, now):
        status = "ended"
    elif status == "active" and row["starts_at"] is not None and now < row["starts_at"]:
        status = "scheduled"
    return {
        "id": int(row["id"]),
        "slug": str(row["slug"]),
        "name": str(row["name"]),
        "subtitle": row["subtitle"],
        "amount_cny": format_cny(int(row["amount_micro_cny"])),
        "valid_days": int(row["valid_days"]),
        "status": status,
        "starts_at": row["starts_at"],
        "ends_at": row["ends_at"],
    }


def _campaign_json(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "slug": str(row["slug"]),
        "name": str(row["name"]),
        "subtitle": row["subtitle"],
        "amount_micro_cny": int(row["amount_micro_cny"]),
        "amount_cny": format_cny(int(row["amount_micro_cny"])),
        "valid_days": int(row["valid_days"]),
        "grant_model_refs": json.loads(row["grant_model_refs_json"] or "[]"),
        "grant_role_id": row["grant_role_id"],
        "max_claims_per_user": int(row["max_claims_per_user"]),
        "auto_redeem_on_claim": bool(row["auto_redeem_on_claim"]),
        "require_credit_billing": bool(row["require_credit_billing"]),
        "default_daily_cap_micro_cny": row["default_daily_cap_micro_cny"],
        "status": str(row["status"]),
        "starts_at": row["starts_at"],
        "ends_at": row["ends_at"],
        "created_by": int(row["created_by"]),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def _upsert_policy(conn: Any, user_id: int, name: str, value: str, now: int) -> None:
    conn.execute(
        """
        INSERT INTO user_policies(policy_id, user_id, name, enabled, value, created_at, updated_at)
        VALUES (?, ?, ?, 1, ?, ?, ?)
        ON CONFLICT(user_id, name) DO UPDATE SET
          enabled = 1, value = excluded.value, updated_at = excluded.updated_at
        """,
        (new_ulid(), user_id, name, value, now, now),
    )


def _merge_model_access(conn: Any, user_id: int, refs: list[str], now: int) -> None:
    row = conn.execute(
        "SELECT value FROM user_policies WHERE user_id = ? AND name = 'model_access' AND enabled = 1",
        (user_id,),
    ).fetchone()
    state: dict[str, Any] = {"model_refs": [], "revision": "0"}
    if row is not None and row["value"]:
        try:
            parsed = json.loads(str(row["value"]))
        except ValueError:
            parsed = {}
        if isinstance(parsed, dict):
            state = parsed
    current = [str(item) for item in state.get("model_refs") or []]
    state["model_refs"] = list(dict.fromkeys([*current, *refs]))
    state["revision"] = new_ulid()
    _upsert_policy(conn, user_id, "model_access", json.dumps(state, sort_keys=True), now)
