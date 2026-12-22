"""Persist the price applicable to each billable usage row at ingestion."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

POLICY_CREDIT_BILLING = "credit_billing"


def _cell(row: Any, name: str, default: Any = None) -> Any:
    keys = row.keys() if hasattr(row, "keys") else ()
    if name not in keys or row[name] is None:
        return default
    return row[name]


@dataclass(frozen=True)
class ModelPricingRow:
    id: int
    model_ref: str
    input_micro_cny_per_1m: int
    output_micro_cny_per_1m: int
    cache_read_micro_cny_per_1m: int
    cache_write_micro_cny_per_1m: int
    effective_from: int
    enabled: bool
    effective_to: int | None = None
    unit: str = "token_1m"
    unit_price_micro_cny: int | None = None
    hold_cap_micro_cny: int | None = None
    cost_input_micro_cny_per_1m: int | None = None
    cost_output_micro_cny_per_1m: int | None = None
    cost_cache_read_micro_cny_per_1m: int | None = None
    cost_cache_write_micro_cny_per_1m: int | None = None
    cost_unit_price_micro_cny: int | None = None
    legacy_voice: bool = False

    def snapshot(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_snapshot(cls, data: str) -> ModelPricingRow:
        return cls(**json.loads(data))

    @classmethod
    def from_row(cls, row: Any, *, legacy_voice: bool = False) -> ModelPricingRow:
        return cls(
            id=int(row["id"]),
            model_ref=str(row["model_ref"]),
            input_micro_cny_per_1m=int(row["input_micro_cny_per_1m"]),
            output_micro_cny_per_1m=int(row["output_micro_cny_per_1m"]),
            cache_read_micro_cny_per_1m=int(row["cache_read_micro_cny_per_1m"]),
            cache_write_micro_cny_per_1m=int(row["cache_write_micro_cny_per_1m"]),
            effective_from=int(row["effective_from"]),
            enabled=bool(row["enabled"]),
            effective_to=_cell(row, "effective_to"),
            unit=str(_cell(row, "unit", "token_1m")),
            unit_price_micro_cny=_cell(row, "unit_price_micro_cny"),
            hold_cap_micro_cny=_cell(row, "hold_cap_micro_cny"),
            cost_input_micro_cny_per_1m=_cell(row, "cost_input_micro_cny_per_1m"),
            cost_output_micro_cny_per_1m=_cell(row, "cost_output_micro_cny_per_1m"),
            cost_cache_read_micro_cny_per_1m=_cell(row, "cost_cache_read_micro_cny_per_1m"),
            cost_cache_write_micro_cny_per_1m=_cell(row, "cost_cache_write_micro_cny_per_1m"),
            cost_unit_price_micro_cny=_cell(row, "cost_unit_price_micro_cny"),
            legacy_voice=legacy_voice,
        )


def is_event_account(role: str, promo_registered: bool = False) -> bool:
    """A campaign can assign a custom role while retaining event membership."""
    return role == "external_event_user" or promo_registered


def is_external_event_user(conn: Any, user_id: int) -> bool:
    row = conn.execute(
        "SELECT role, promo_registered FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    return row is not None and is_event_account(str(row["role"]), bool(row["promo_registered"]))


def credit_billing_enabled(conn: Any, user_id: int) -> bool:
    # A legacy policy alone must never switch an employee to prepaid billing.
    return is_external_event_user(conn, user_id)


def active_model_refs(conn: Any, now: int) -> set[str]:
    rows = conn.execute(
        """SELECT model_ref, enabled FROM model_pricing
           WHERE effective_from <= ? AND (effective_to IS NULL OR effective_to > ?)
             AND model_ref NOT LIKE ?
           ORDER BY effective_from DESC, id DESC""",
        (now, now, "plugin:%"),
    )
    latest: dict[str, bool] = {}
    for row in rows:
        latest.setdefault(row["model_ref"], bool(row["enabled"]))
    return {ref for ref, enabled in latest.items() if enabled}


def lookup_exact_pricing(conn: Any, model_ref: str, now: int) -> ModelPricingRow | None:
    row = conn.execute(
        "SELECT * FROM model_pricing WHERE model_ref=? AND effective_from<=? "
        "AND (effective_to IS NULL OR effective_to>?) ORDER BY effective_from DESC, id DESC LIMIT 1",
        (model_ref, now, now),
    ).fetchone()
    return ModelPricingRow.from_row(row) if row is not None and row["enabled"] else None


def lookup_pricing(conn: Any, model_ref: str, now: int) -> ModelPricingRow | None:
    ref = model_ref.strip()
    if not ref:
        return None
    if "/" in ref or ref.startswith("plugin:"):
        price = lookup_exact_pricing(conn, ref, now)
        if price is None and ref in {"plugin:asr", "plugin:tts"}:
            # Once a split rate takes effect, its expiry or suspension is intentional.
            if conn.execute(
                "SELECT 1 FROM model_pricing WHERE model_ref=? AND effective_from<=? LIMIT 1",
                (ref, now),
            ).fetchone():
                return None
            return lookup_exact_pricing(conn, "plugin:voice", now)
        return price

    # Bare names occur in historical usage and provider responses. Count distinct
    # providers, including known providers with no price or a disabled price.
    rows = conn.execute(
        """SELECT DISTINCT model_ref FROM model_pricing WHERE effective_from <= ?
        AND (effective_to IS NULL OR effective_to>?)""",
        (now, now),
    ).fetchall()
    qualified = {r["model_ref"] for r in rows if r["model_ref"].partition("/")[2] == ref}
    for provider in conn.execute(
        "SELECT name, models_json FROM providers WHERE models_json IS NOT NULL"
    ):
        try:
            models = json.loads(provider["models_json"])
        except (ValueError, TypeError):
            continue
        if isinstance(models, list) and any(
            isinstance(model, dict) and model.get("id") == ref for model in models
        ):
            qualified.add(f"{provider['name']}/{ref}")
    if len(qualified) > 1:
        return None
    return lookup_exact_pricing(conn, next(iter(qualified), ref), now)


def capture_usage_price(
    conn: Any, usage_id: int, model_ref: str, price: ModelPricingRow | None
) -> None:
    values = (
        (None, None, None, None, None)
        if price is None
        else (
            price.id,
            price.input_micro_cny_per_1m,
            price.cache_read_micro_cny_per_1m,
            price.cache_write_micro_cny_per_1m,
            price.output_micro_cny_per_1m,
        )
    )
    conn.execute(
        """
        INSERT INTO credit_usage_settlements(
          usage_log_id,status,model_ref,pricing_id,input_rate,cache_read_rate,cache_write_rate,output_rate,pricing_snapshot
        ) VALUES (?,?,?,?,?,?,?,?,?)
        ON CONFLICT (usage_log_id) DO UPDATE SET
          status=excluded.status,model_ref=excluded.model_ref,pricing_id=excluded.pricing_id,
          input_rate=excluded.input_rate,cache_read_rate=excluded.cache_read_rate,
          cache_write_rate=excluded.cache_write_rate,output_rate=excluded.output_rate,pricing_snapshot=excluded.pricing_snapshot
        WHERE credit_usage_settlements.pricing_id IS NULL AND credit_usage_settlements.status <> 'settled'
        """,
        (
            usage_id,
            "missing_price" if price is None else "pending",
            model_ref if price is None else price.model_ref,
            *values,
            price.snapshot() if price else None,
        ),
    )
