"""
Webhook event recovery service.

Responsible for recovering dead-lettered WebhookEvents so they can
re-enter the normal processing pipeline.

Public API
----------
``recover_webhook_event(event)``
    Validate preconditions and reset a dead-lettered WebhookEvent to
    the RECEIVED state, ready for re-processing.

``recover_and_dispatch(event)``
    Orchestrate recovery and Celery dispatch in a single call.
    Keeps domain recovery logic separate from task execution.

Design notes
------------
The ``recover_webhook_event`` function validates that the event is in the
DEAD_LETTER state before resetting its fields.  It intentionally does NOT
dispatch the event into the Celery pipeline — that responsibility belongs
to the caller.

``recover_and_dispatch`` composes recovery with Celery dispatch via a lazy
import of the task, avoiding circular dependencies and keeping the domain
service free of Celery coupling at module level.
"""

from __future__ import annotations

import logging

from apps.webhooks.exceptions import WebhookRecoveryError
from apps.webhooks.models import WebhookEvent

logger = logging.getLogger(__name__)


def recover_webhook_event(event: WebhookEvent) -> None:
    """Recover a dead-lettered WebhookEvent.

    Parameters
    ----------
    event:
        A WebhookEvent instance that has already been saved to the database.

    Raises
    ------
    WebhookRecoveryError
        If the event is not in the ``DEAD_LETTER`` state.

    Notes
    -----
    This function resets the event so it can safely enter the normal
    pipeline again.  It does NOT directly process or dispatch the event —
    that responsibility belongs to the Celery task (or other caller) that
    invokes this function.
    """
    if event.status != WebhookEvent.Status.DEAD_LETTER:
        raise WebhookRecoveryError(
            f"Cannot recover event {event.id}: "
            f"status is '{event.status}', expected 'dead_letter'."
        )

    logger.info(
        "Recovering dead-lettered webhook event %s (provider=%s, event_type=%s)",
        event.id,
        event.provider,
        event.event_type,
    )

    event.status = WebhookEvent.Status.RECEIVED
    event.retry_count = 0
    event.error_message = None
    event.failed_at = None
    event.processed_at = None
    event.save(
        update_fields=["status", "retry_count", "error_message", "failed_at", "processed_at"]
    )


def recover_and_dispatch(event: WebhookEvent) -> None:
    """Recover a dead-lettered event and queue it for processing.

    This is the orchestration entry point that callers (views, management
    commands, scripts) should use when they want to recover an event AND
    have it re-enter the normal Celery processing pipeline.

    Parameters
    ----------
    event:
        A WebhookEvent instance that has already been saved to the database.

    Raises
    ------
    WebhookRecoveryError
        If the event is not in the ``DEAD_LETTER`` state.

    Notes
    -----
    The Celery task is dispatched via a lazy import to avoid circular
dependencies.  Recovery and dispatch are deliberately sequenced:
recovery must succeed before the task is queued, so a recovery failure
never results in a phantom dispatch.
    """
    recover_webhook_event(event)

    # Lazy import avoids circular dependency and keeps the domain function
    # free of Celery coupling at module level.
    from apps.webhooks.tasks import process_webhook_event

    logger.info(
        "Dispatching recovered event %s to Celery",
        event.id,
    )
    process_webhook_event.delay(str(event.id))
