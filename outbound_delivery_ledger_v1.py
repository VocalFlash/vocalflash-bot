"""Pure, storage-agnostic outbound delivery ledger contract.

This module is a deterministic state-transition contract only. It is NOT a durable
store, transaction manager, or production outbox implementation.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any


STATES = frozenset({
    "queued",
    "sending",
    "accepted_by_provider",
    "delivered",
    "read",
    "failed_definitive",
    "outcome_unknown",
    "failed_permanent",
})

# Events deliberately avoid an implicit retry from ambiguous states. Callback
# events are monotonic and idempotent; the store must still verify that the
# callback wamid matches the ledger row and the authenticated business/phone.
_ALLOWED = {
    "queued": {"claim": "sending", "permanent_failure": "failed_permanent"},
    "sending": {
        "provider_accepted": "accepted_by_provider",
        "definitive_rejection": "failed_definitive",
        "ambiguous_result": "outcome_unknown",
        "permanent_failure": "failed_permanent",
    },
    "accepted_by_provider": {
        "callback_accepted": "accepted_by_provider",
        "callback_delivered": "delivered",
        "callback_read": "read",
    },
    "delivered": {
        "callback_accepted": "delivered",
        "callback_delivered": "delivered",
        "callback_read": "read",
    },
    "read": {
        "callback_accepted": "read",
        "callback_delivered": "read",
        "callback_read": "read",
    },
    "failed_definitive": {"explicit_retry": "queued"},
    "outcome_unknown": {
        "callback_accepted": "accepted_by_provider",
        "callback_delivered": "delivered",
        "callback_read": "read",
        "operator_confirmed_not_accepted": "queued",
    },
    "failed_permanent": {},
}


def logical_intent_key(
    tenant_id: str,
    channel: str,
    source_event_id: str,
    purpose: str,
    revision: str,
) -> str:
    """Return a stable opaque key from required non-content identity fields."""
    parts = (tenant_id, channel, source_event_id, purpose, revision)
    if any(not isinstance(value, str) or not value.strip() for value in parts):
        raise ValueError("all logical intent identity fields must be non-empty strings")
    canonical = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _valid_wamid(value: str | None) -> bool:
    return isinstance(value, str) and value.startswith("wamid.") and len(value) > 6


def transition(
    current_state: str,
    event: str,
    *,
    provider_message_id: str | None = None,
    operator_evidence: str | None = None,
) -> dict[str, Any]:
    """Validate one proposed state transition and return its safe result.

    Provider acceptance and every Meta status callback require a syntactically
    valid wamid. The durable store must compare callback wamid and business/
    phone binding with the persisted attempt before applying this transition.
    Re-opening an unknown attempt requires explicit operator evidence; lease
    expiry alone is never sufficient.
    """
    if current_state not in STATES:
        raise ValueError("unknown current delivery state")
    next_state = _ALLOWED.get(current_state, {}).get(event)
    if next_state is None:
        raise ValueError(f"transition not allowed: {current_state} + {event}")

    if event in {"provider_accepted", "callback_accepted", "callback_delivered", "callback_read"}:
        if not _valid_wamid(provider_message_id):
            raise ValueError("provider acceptance/callback requires a valid wamid")

    result: dict[str, Any] = {
        "state": next_state,
        "callback_noop": event.startswith("callback_") and next_state == current_state,
    }
    if event in {"provider_accepted", "callback_accepted", "callback_delivered", "callback_read"}:
        result["provider_message_id"] = provider_message_id
    if event == "operator_confirmed_not_accepted":
        if not isinstance(operator_evidence, str) or len(operator_evidence.strip()) < 8:
            raise ValueError("operator resolution requires auditable evidence")
        result["resolution"] = "operator_confirmed_not_accepted"
    return result
