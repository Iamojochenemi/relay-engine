"""Webhook event handlers — provider-specific business logic.

Each provider has its own module (``paystack.py``, etc.) containing
handler functions keyed by event type.  The ``registry`` module
provides the dispatcher that routes a ``NormalizedWebhookEvent`` to
the correct handler.

Public API
----------
``dispatch(normalized_event)``
    Route a normalized event to its registered handler.
"""

from apps.webhooks.services.handlers.registry import dispatch

__all__ = ["dispatch"]
