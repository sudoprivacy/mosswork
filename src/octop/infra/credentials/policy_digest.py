"""Canonical target-policy snapshot and digest.

The digest feeds two needs_review triggers: template PATCH that widens or
changes the policy, and cron bindings whose requirement_digest is the template
snapshot taken at bind time.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from octop.infra.credentials.models import TargetPolicy


def canonical_policy_snapshot(kind: str, policy: TargetPolicy) -> dict[str, Any]:
    return {
        "kind": kind,
        "base_url": policy.base_url,
        "allowed_path_prefixes": sorted(policy.allowed_path_prefixes),
        "allowed_methods": sorted(policy.allowed_methods),
        "network_scope": policy.network_scope,
        "allow_cross_origin_redirect": policy.allow_cross_origin_redirect,
        "header_name": policy.header_name,
        "authorization_url": policy.authorization_url,
        "token_url": policy.token_url,
    }


def policy_digest(kind: str, policy: TargetPolicy) -> str:
    payload = json.dumps(
        canonical_policy_snapshot(kind, policy), sort_keys=True, ensure_ascii=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
