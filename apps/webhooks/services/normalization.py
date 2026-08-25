from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from apps.webhooks.models import WebhookEvent


# ---------------------------------------------------------------------------
# Paystack normalizer
# ---------------------------------------------------------------------------


def normalize_paystack_event(event: WebhookEvent) -> NormalizedWebhookEvent:
    """Convert a persisted Paystack WebhookEvent into a NormalizedWebhookEvent.

    Reads from ``event.payload`` (the original JSON body) and extracts the
    common fields that downstream processing cares about.
    """
    payload: dict[str, Any] = event.payload
    data: dict[str, Any] = payload.get("data") or {}

    raw_id = data.get("id")
    provider_event_id = str(raw_id) if raw_id is not None else None

    return NormalizedWebhookEvent(
        provider="paystack",
        event_type=event.event_type,
        resource_type="transaction",
        data=data,
        original_event_id=str(event.id),
        provider_event_id=provider_event_id,
        reference=data.get("reference"),
        amount=data.get("amount"),
        currency=data.get("currency"),
    )


# ---------------------------------------------------------------------------
# Flutterwave normalizer
# ---------------------------------------------------------------------------


def normalize_flutterwave_event(event: WebhookEvent) -> NormalizedWebhookEvent:
    """Convert a persisted Flutterwave WebhookEvent into a NormalizedWebhookEvent.

    Reads from ``event.payload`` (the original JSON body) and extracts the
    common fields that downstream processing cares about.

    Flutterwave payload structure (charge.completed)::

        {
            "id": "wbk_...",          # webhook delivery ID (NOT the transaction ID)
            "type": "charge.completed",
            "data": {
                "id": "chg_...",        # transaction/charge ID (this is the provider event ID)
                "status": "succeeded",
                "reference": "...",
                "amount": 2500,
                "currency": "KES",
            }
        }
    """
    payload: dict[str, Any] = event.payload
    data: dict[str, Any] = payload.get("data") or {}

    # data.id is the charge/transaction ID — the real provider event ID.
    # The top-level payload "id" is just the webhook delivery ID and
    # must NOT be used as the provider event identifier.
    provider_event_id = data.get("id")
    if provider_event_id is not None:
        provider_event_id = str(provider_event_id)

    return NormalizedWebhookEvent(
        provider="flutterwave",
        event_type=event.event_type,
        resource_type="transaction",
        data=data,
        original_event_id=str(event.id),
        provider_event_id=provider_event_id,
        reference=data.get("reference"),
        amount=data.get("amount"),
        currency=data.get("currency"),
    )


@dataclass
class NormalizedWebhookEvent:
    """Internal contract representing a normalized webhook event.

    Provider-specific adapters will convert raw payloads into this
    structure so downstream processing can work with a single schema.
    """

    provider: str
    event_type: str
    resource_type: str
    data: dict
    original_event_id: str | None = None
    provider_event_id: str | None = None
    reference: str | None = None
    amount: int | None = None
    currency: str | None = None
