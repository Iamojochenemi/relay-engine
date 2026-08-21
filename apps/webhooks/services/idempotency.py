"""
Idempotency key generation for webhook events.

Provider-specific extraction isolates each provider's payload structure
without abstract base classes or factories.  Adding a new provider means
adding a new ``_extract_<provider>`` function and registering it in the
``_EXTRACTORS`` dict at the bottom of this module.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from apps.webhooks.exceptions import IdempotencyKeyError
from apps.webhooks.models import WebhookEvent


# ---------------------------------------------------------------------------
# Provider-specific extractors
# ---------------------------------------------------------------------------


def _extract_paystack(payload: dict[str, Any]) -> str:
    """Extract the primary identifier from a Paystack webhook payload.

    Paystack structure (confirmed from docs):
        {
          "event": "charge.success",
          "data": {
            "id": 12345678,           # numeric transaction ID
            "reference": "abc123...",  # unique reference
            ...
          }
        }

    Priority:
        1. ``data.id``          — numeric, uniquely identifies the transaction
        2. ``data.reference``   — unique reference string
    """
    data = payload.get("data")
    if not isinstance(data, dict):
        raise IdempotencyKeyError(
            "Paystack payload is missing the 'data' object."
        )

    tx_id = data.get("id")
    if tx_id is not None:
        return str(tx_id)

    reference = data.get("reference")
    if reference:
        return f"ref:{reference}"

    raise IdempotencyKeyError(
        "Paystack payload does not contain a reliable identifier "
        "('data.id' or 'data.reference')."
    )


def _extract_flutterwave(payload: dict[str, Any]) -> str:
    """Extract the primary identifier from a Flutterwave webhook payload.

    Flutterwave structure (confirmed from docs):
        {
          "id": "wbk_...",       # webhook ID (NOT the transaction)
          "type": "charge.completed",
          "timestamp": 1735116884019,
          "data": {
            "id": "chg_Hq4oBRTJ4r",   # charge/transaction ID
            "reference": "...",         # unique reference
            ...
          }
        }

    Priority:
        1. ``data.id``          — string charge ID (e.g. "chg_Hq4oBRTJ4r")
        2. ``data.reference``   — unique reference string
    """
    data = payload.get("data")
    if not isinstance(data, dict):
        raise IdempotencyKeyError(
            "Flutterwave payload is missing the 'data' object."
        )

    charge_id = data.get("id")
    if charge_id:
        return str(charge_id)

    reference = data.get("reference")
    if reference:
        return f"ref:{reference}"

    raise IdempotencyKeyError(
        "Flutterwave payload does not contain a reliable identifier "
        "('data.id' or 'data.reference')."
    )


# Registry mapping provider slug → extractor callable.
_EXTRACTORS: dict[str, Any] = {
    WebhookEvent.Provider.PAYSTACK: _extract_paystack,
    WebhookEvent.Provider.FLUTTERWAVE: _extract_flutterwave,
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def generate_idempotency_key(
    provider: str,
    event_type: str,
    payload: dict[str, Any],
) -> str:
    """Return a deterministic idempotency key for a webhook event.

    The key is a SHA-256 hex digest of a canonical string built from:

        ``<provider>|<event_type>|<primary_identifier>``

    This guarantees:
    - Same logically identical webhook → same key.
    - Different transactions → different keys.
    - Same identifier from different providers → different keys.
    - Irrelevant / unstable payload fields are excluded.
    """
    extractor = _EXTRACTORS.get(provider)
    if extractor is None:
        raise IdempotencyKeyError(
            f"No idempotency extractor registered for provider '{provider}'."
        )

    primary_id = extractor(payload)

    canonical = f"{provider}|{event_type}|{primary_id}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
