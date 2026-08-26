import logging

from celery import shared_task
from django.db import transaction
from django.utils import timezone

from apps.webhooks.exceptions import RetryableWebhookError
from apps.webhooks.services.processing import (
    process_webhook_event as _process_event,
)

logger = logging.getLogger(__name__)

# Retry configuration — easy to change later via settings or env vars.
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 30  # seconds; exponential: 30s, 60s, 120s


@shared_task
def ping():
    """Minimal task to verify Celery autodiscovery is working."""
    return "pong"


@shared_task(bind=True, max_retries=MAX_RETRIES)
def process_webhook_event(self, event_id: str):
    """Process a persisted WebhookEvent asynchronously.

    Lifecycle:
        RECEIVED → PROCESSING → PROCESSED (success)
        RECEIVED → PROCESSING → retry (transient failure)
        RECEIVED → PROCESSING → FAILED (permanent failure)
        RECEIVED → PROCESSING → DEAD_LETTER (retries exhausted)

    RetryableWebhookError triggers bounded retries with exponential
    backoff.  All other exceptions are treated as permanent failures.

    Uses ``select_for_update()`` to acquire a row-level lock during the
    RECEIVED → PROCESSING transition, preventing concurrent workers from
    processing the same event simultaneously.
    """
    from apps.webhooks.models import WebhookEvent

    # --- Phase 1: Acquire row lock and transition to PROCESSING ---
    # The atomic block ensures the lock is held only for the state
    # transition.  The lock is released when the block exits, which
    # keeps the processing window short and avoids holding locks
    # across network calls in the handler.
    try:
        with transaction.atomic():
            event = WebhookEvent.objects.select_for_update().get(pk=event_id)

            if event.status not in (
                WebhookEvent.Status.RECEIVED,
                WebhookEvent.Status.PROCESSING,
            ):
                logger.info(
                    "process_webhook_event: event %s is in '%s' state, "
                    "skipping.",
                    event_id,
                    event.status,
                )
                return

            # Only transition if currently RECEIVED (first attempt).
            # PROCESSING means a retry — status was already set.
            if event.status == WebhookEvent.Status.RECEIVED:
                event.status = WebhookEvent.Status.PROCESSING
                event.processing_started_at = timezone.now()
                event.save(update_fields=["status", "processing_started_at"])
    except WebhookEvent.DoesNotExist:
        logger.warning(
            "process_webhook_event: event %s not found, skipping.", event_id
        )
        return

    # --- Phase 2: Process outside the atomic block ---
    # The lock is now released.  Processing happens outside the atomic
    # block so that status saves (PROCESSED, FAILED, DEAD_LETTER) are
    # committed independently.  If the worker crashes between phase 1
    # and phase 2, the event remains PROCESSING; with CELERY_TASK_ACKS_LATE
    # it will be re-queued and re-processed by another worker.
    try:
        _process_event(event)

        # Success — transition to PROCESSED
        event.status = WebhookEvent.Status.PROCESSED
        event.processed_at = timezone.now()
        event.processing_started_at = None
        event.error_message = None
        event.save(
            update_fields=["status", "processed_at", "error_message", "processing_started_at"]
        )

    except RetryableWebhookError as exc:
        # Transient failure — retry with exponential backoff.
        event.retry_count += 1
        event.error_message = str(exc)

        if event.retry_count >= MAX_RETRIES:
            # Retries exhausted — dead letter.
            logger.warning(
                "process_webhook_event: retries exhausted for event %s "
                "(attempt %d/%d), marking DEAD_LETTER",
                event_id,
                event.retry_count,
                MAX_RETRIES,
            )
            event.status = WebhookEvent.Status.DEAD_LETTER
            event.failed_at = timezone.now()
            event.processing_started_at = None
            event.save(
                update_fields=[
                    "status",
                    "retry_count",
                    "error_message",
                    "failed_at",
                    "processing_started_at",
                ]
            )
            return

        # Still have retries left — save state and schedule retry.
        logger.warning(
            "process_webhook_event: retryable failure for event %s "
            "(attempt %d/%d): %s",
            event_id,
            event.retry_count,
            MAX_RETRIES,
            exc,
        )
        event.save(update_fields=["retry_count", "error_message"])

        countdown = RETRY_BACKOFF_BASE * (2 ** (event.retry_count - 1))
        raise self.retry(exc=exc, countdown=countdown)

    except Exception as exc:
        # Permanent failure — no retry.
        logger.exception(
            "process_webhook_event: permanent failure for event %s",
            event_id,
        )
        event.status = WebhookEvent.Status.FAILED
        event.error_message = str(exc)
        event.failed_at = timezone.now()
        event.processing_started_at = None
        event.save(
            update_fields=["status", "error_message", "failed_at", "processing_started_at"]
        )
        raise
