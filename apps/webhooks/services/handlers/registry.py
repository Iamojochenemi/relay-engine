"""Handler registry and dispatcher.

Maps ``(provider, event_type)`` pairs to handler callables and routes
``NormalizedWebhookEvent`` instances to the correct one.
"""

from __future__ import annotations

import logging
from typing import Callable

from apps.webhooks.exceptions import WebhookProcessingError
from apps.webhooks.services.handlers import flutterwave, paystack
from apps.webhooks.services.normalization import NormalizedWebhookEvent

logger = logging.getLogger(__name__)

# Registry: (provider, event_type) → handler callable.
# Each handler signature: (NormalizedWebhookEvent) -> None
_HANDLERS: dict[tuple[str, str], Callable[[NormalizedWebhookEvent], None]] = {
    ("paystack", "charge.success"): paystack.handle_charge_success,
    ("flutterwave", "charge.completed"): flutterwave.handle_charge_completed,
}


def dispatch(normalized: NormalizedWebhookEvent) -> None:
    """Route a normalized event to its registered handler.

    Parameters
    ----------
    normalized:
        A ``NormalizedWebhookEvent`` produced by the normalizer layer.

    Raises
    ------
    WebhookProcessingError
        If no handler is registered for the event's ``provider`` +
        ``event_type`` combination.
    """
    key = (normalized.provider, normalized.event_type)
    handler = _HANDLERS.get(key)

    if handler is None:
        raise WebhookProcessingError(
            f"No handler registered for provider='{normalized.provider}', "
            f"event_type='{normalized.event_type}'."
        )

    logger.info(
        "Dispatching %s.%s to %s",
        normalized.provider,
        normalized.event_type,
        handler.__name__,
    )

    handler(normalized)
