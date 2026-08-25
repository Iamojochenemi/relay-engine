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
