"""Flutterwave webhook event handlers.

Each function handles a single event type and receives an already-normalized
``NormalizedWebhookEvent``.  These functions persist business-side effects
within a transaction to ensure atomicity and idempotency.
"""

from __future__ import annotations

import logging

from django.db import IntegrityError, transaction

from apps.webhooks.models import TransactionRecord, WebhookEvent
from apps.webhooks.services.normalization import NormalizedWebhookEvent

logger = logging.getLogger(__name__)


def handle_charge_completed(event: NormalizedWebhookEvent) -> None:
    """Handle a Flutterwave ``charge.completed`` event.

    Creates a durable ``TransactionRecord`` that captures the business
    result of this transaction.  The unique constraint on
    ``(provider, provider_event_id)`` ensures duplicate webhook
    deliveries cannot create duplicate records.

    Parameters
    ----------
    event:
        A normalized representation of the Flutterwave charge.completed webhook.

    Notes
    -----
    This function is idempotent: the first delivery creates a
    ``TransactionRecord``; subsequent deliveries for the same
    ``(provider, provider_event_id)`` are treated as no-ops.

    The ``transaction.atomic()`` block ensures that a failure during
    record creation rolls back cleanly.  The ``IntegrityError`` catch
    handles the race condition where two concurrent deliveries both
    attempt to insert the same record — the first wins, the second
    detects the duplicate and returns silently.
    """
    logger.info(
        "Flutterwave charge.completed — provider_event_id=%s, reference=%s, "
        "amount=%s, currency=%s",
        event.provider_event_id,
        event.reference,
        event.amount,
        event.currency,
    )

    if event.provider_event_id is None:
        logger.warning(
            "Flutterwave charge.completed has no provider_event_id — "
            "skipping TransactionRecord creation (reference=%s)",
            event.reference,
        )
        return

    webhook_event = WebhookEvent.objects.get(pk=event.original_event_id)

    try:
        with transaction.atomic():
            TransactionRecord.objects.create(
                webhook_event=webhook_event,
                provider="flutterwave",
                provider_event_id=event.provider_event_id,
                reference=event.reference,
                amount=event.amount,
                currency=event.currency,
            )
    except IntegrityError:
        # Duplicate delivery — the record already exists.  This is a
        # successful idempotent no-op, not a failure.  The unique
        # constraint on (provider, provider_event_id) is the safety
        # net that makes this catch correct.
        logger.info(
            "TransactionRecord already exists for provider_event_id=%s "
            "— idempotent no-op",
            event.provider_event_id,
        )
        return

    logger.info(
        "TransactionRecord created for provider_event_id=%s",
        event.provider_event_id,
    )
