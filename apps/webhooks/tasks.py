import logging

from celery import shared_task
from django.utils import timezone

from apps.webhooks.services.processing import (
    process_webhook_event as _process_event,
)

logger = logging.getLogger(__name__)


@shared_task
def ping():
    """Minimal task to verify Celery autodiscovery is working."""
    return "pong"


@shared_task
def process_webhook_event(event_id: str):
    """Process a persisted WebhookEvent asynchronously.

    Transitions: RECEIVED → PROCESSING → PROCESSED (or FAILED on error).
    """
    from apps.webhooks.models import WebhookEvent

    try:
        event = WebhookEvent.objects.get(pk=event_id)
    except WebhookEvent.DoesNotExist:
        logger.warning("process_webhook_event: event %s not found, skipping.", event_id)
        return

    # Transition to PROCESSING
    event.status = WebhookEvent.Status.PROCESSING
    event.save(update_fields=["status"])

    try:
        # Delegate business logic to the processing service.
        _process_event(event)

        # Transition to PROCESSED
        event.status = WebhookEvent.Status.PROCESSED
        event.processed_at = timezone.now()
        event.save(update_fields=["status", "processed_at"])

    except Exception as exc:
        logger.exception("process_webhook_event: failed for event %s", event_id)
        event.status = WebhookEvent.Status.FAILED
        event.error_message = str(exc)
        event.save(update_fields=["status", "error_message"])
        raise
