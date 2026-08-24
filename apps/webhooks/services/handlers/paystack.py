"""Paystack webhook event handlers.

Each function handles a single event type and receives an already-normalized
``NormalizedWebhookEvent``.  These functions do NOT modify database state
— they contain logging and (in the future) business-side effects.
"""

from __future__ import annotations

import logging

from apps.webhooks.services.normalization import NormalizedWebhookEvent

logger = logging.getLogger(__name__)


def handle_charge_success(event: NormalizedWebhookEvent) -> None:
    """Handle a Paystack ``charge.success`` event.

    Parameters
    ----------
    event:
        A normalized representation of the Paystack charge.success webhook.
    """
    logger.info(
        "Paystack charge.success — provider_event_id=%s, reference=%s, "
        "amount=%s, currency=%s",
        event.provider_event_id,
        event.reference,
        event.amount,
        event.currency,
    )
