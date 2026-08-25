"""
Webhook event processing service.

Responsible for the business logic that runs against a persisted
WebhookEvent.  This module intentionally has no Celery, DRF, or
Django-view dependencies — it receives a model instance and operates
on it.

Public API
----------
``process_webhook_event(event)``
    Validate preconditions and execute provider-specific business logic
    against the given WebhookEvent.

Design notes
------------
The function validates that the event is in a processable state before
normalizing the payload.  Provider-specific normalizers are dispatched
based on ``event.provider``.  Unsupported providers raise an error.
"""

from __future__ import annotations

import logging
from typing import Any

from apps.webhooks.exceptions import WebhookProcessingError
from apps.webhooks.models import WebhookEvent
from apps.webhooks.services.handlers import dispatch
from apps.webhooks.services.normalization import (
    NormalizedWebhookEvent,
    normalize_flutterwave_event,
    normalize_paystack_event,
)

logger = logging.getLogger(__name__)


def process_webhook_event(event: WebhookEvent) -> None:
    """Process a persisted WebhookEvent.

    Parameters
    ----------
    event:
        A WebhookEvent instance that has already been saved to the database.

    Raises
    ------
    WebhookProcessingError
        If the event is not in the ``RECEIVED`` state, meaning it has
        already been processed, is currently being processed, or has
        failed.  The caller should not retry in this case.

    Notes
    -----
    This function performs provider-specific business logic only.  It does
    NOT modify the event's ``status``, ``processed_at``, or
    ``error_message`` fields — that responsibility belongs to the Celery
    task (or other caller) that wraps this function.
    """
    if event.status not in (
        WebhookEvent.Status.RECEIVED,
        WebhookEvent.Status.PROCESSING,
    ):
        raise WebhookProcessingError(
            f"Cannot process event {event.id}: "
            f"status is '{event.status}', expected 'received' or 'processing'."
        )

    logger.info(
        "Processing webhook event %s (provider=%s, event_type=%s)",
        event.id,
        event.provider,
        event.event_type,
    )

    # --- Normalize the raw payload into the internal contract ---
    normalized = _normalize(event)

    logger.info(
        "Normalized event %s: provider_event_id=%s, reference=%s",
        normalized.event_type,
        normalized.provider_event_id,
        normalized.reference,
    )

    # --- Dispatch to provider-specific handler ---
    dispatch(normalized)


def _normalize(event: WebhookEvent) -> NormalizedWebhookEvent:
    """Dispatch to the correct provider normalizer.

    Parameters
    ----------
    event:
        A persisted WebhookEvent.

    Returns
    -------
    NormalizedWebhookEvent
        The normalized representation of the webhook payload.

    Raises
    ------
    WebhookProcessingError
        If the event's provider does not have a normalizer registered.
    """
    normalizers: dict[str, Any] = {
        WebhookEvent.Provider.PAYSTACK: normalize_paystack_event,
        WebhookEvent.Provider.FLUTTERWAVE: normalize_flutterwave_event,
    }

    normalizer = normalizers.get(event.provider)
    if normalizer is None:
        raise WebhookProcessingError(
            f"No normalizer registered for provider '{event.provider}' "
            f"(event {event.id})."
        )

    return normalizer(event)

