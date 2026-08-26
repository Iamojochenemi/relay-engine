"""
Webhook ingestion endpoints.

Each endpoint follows the same flow:
    1. Read the exact raw request body (bytes).
    2. Verify the provider signature BEFORE any payload processing.
    3. Parse the JSON payload.
    4. Generate the idempotency key.
    5. Attempt to persist a WebhookEvent.
    6. Use the database UniqueConstraint as the final duplicate guard.

A successful response means the event was verified and persisted — it does
NOT mean the event has been fully processed.
"""

from __future__ import annotations

import json
import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from apps.webhooks.throttling import WebhookIngestionThrottle

from apps.webhooks.exceptions import (
    IdempotencyKeyError,
    SignatureConfigurationError,
    WebhookRecoveryError,
)
from apps.webhooks.models import WebhookEvent
from apps.webhooks.services.idempotency import generate_idempotency_key
from apps.webhooks.services.recovery import recover_and_dispatch
from apps.webhooks.services.signature import verify_webhook_signature
from apps.webhooks.tasks import process_webhook_event

logger = logging.getLogger(__name__)


def _handle_webhook(request, provider: str) -> Response:
    """Core ingestion logic shared by both provider endpoints.

    Parameters
    ----------
    request:
        DRF Request object.
    provider:
        Provider slug (must match a ``WebhookEvent.Provider`` value).
    """
    # --- Step 1: Access the raw request body as bytes ---
    raw_body: bytes = request.body

    # --- Step 1b: Enforce explicit body size limit (defense-in-depth) ---
    # CommonMiddleware already enforces DATA_UPLOAD_MAX_MEMORY_SIZE,
    # but this check provides a documented, logged safety net.
    max_body_size = getattr(settings, "WEBHOOK_MAX_BODY_SIZE", 1024 * 1024)
    if len(raw_body) > max_body_size:
        logger.warning(
            "Webhook rejected: payload size %d bytes exceeds limit %d bytes "
            "for provider=%s",
            len(raw_body),
            max_body_size,
            provider,
        )
        return Response(
            {"detail": "Payload too large."},
            status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )

    # --- Step 2: Verify the provider signature BEFORE trusting the payload ---
    try:
        is_valid = verify_webhook_signature(provider, raw_body, request.headers)
    except SignatureConfigurationError:
        logger.exception(
            "Webhook signature configuration error for provider=%s", provider
        )
        return Response(
            {"detail": "Internal configuration error."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    if not is_valid:
        return Response(
            {"detail": "Invalid signature."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # --- Step 3: Parse the JSON payload ---
    try:
        payload = json.loads(raw_body)
    except (json.JSONDecodeError, ValueError):
        return Response(
            {"detail": "Malformed JSON payload."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # --- Step 4: Extract event type ---
    event_type = payload.get("event") or payload.get("type")
    if not event_type:
        return Response(
            {"detail": "Missing event type in payload."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # --- Step 5: Generate the idempotency key ---
    try:
        idempotency_key = generate_idempotency_key(provider, event_type, payload)
    except IdempotencyKeyError:
        logger.warning(
            "Could not generate idempotency key for provider=%s event_type=%s",
            provider,
            event_type,
        )
        return Response(
            {"detail": "Could not determine event identifier."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # --- Step 6: Persist the WebhookEvent ---
    try:
        with transaction.atomic():
            event = WebhookEvent.objects.create(
                provider=provider,
                event_type=event_type,
                idempotency_key=idempotency_key,
                payload=payload,
                # status defaults to RECEIVED via the model
            )

            def _dispatch_task():
                try:
                    process_webhook_event.delay(str(event.id))
                except Exception:
                    # Redis/Broker unavailable at commit time — event is
                    # persisted but will not be processed automatically.
                    # Log loudly so ops can intervene or manually recover.
                    logger.exception(
                        "Failed to dispatch task for event %s after commit. "
                        "The event is persisted but will not be processed "
                        "until manually recovered or re-dispatched.",
                        event.id,
                    )

            transaction.on_commit(_dispatch_task)
    except IntegrityError:
        # UniqueConstraint on (provider, idempotency_key) — this is a duplicate.
        # The constraint is the final guard against race-condition duplicates.
        # The atomic() block above means the IntegrityError only rolls back
        # the inner savepoint, keeping the outer transaction usable.
        return Response(
            {"status": "duplicate"},
            status=status.HTTP_200_OK,
        )
    except Exception:
        logger.exception("Failed to persist webhook event for provider=%s", provider)
        return Response(
            {"detail": "Internal server error."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return Response(
        {"status": "accepted", "event_id": str(event.id)},
        status=status.HTTP_202_ACCEPTED,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([WebhookIngestionThrottle])
def paystack_webhook(request):
    """Receive and validate a Paystack webhook."""
    return _handle_webhook(request, WebhookEvent.Provider.PAYSTACK)


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([WebhookIngestionThrottle])
def flutterwave_webhook(request):
    """Receive and validate a Flutterwave webhook."""
    return _handle_webhook(request, WebhookEvent.Provider.FLUTTERWAVE)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def recover_webhook_event(request, event_id):
    """Recover a dead-lettered WebhookEvent and requeue for processing.

    POST /api/v1/webhooks/events/<event_id>/recover/

    Looks up the event by UUID, validates it is in DEAD_LETTER state,
    resets it to RECEIVED, and dispatches the Celery processing task.
    """
    try:
        event = WebhookEvent.objects.get(pk=event_id)
    except WebhookEvent.DoesNotExist:
        return Response(
            {"detail": "Event not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    try:
        recover_and_dispatch(event)
    except WebhookRecoveryError as exc:
        return Response(
            {"detail": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )

    event.refresh_from_db()
    return Response(
        {"status": "recovered", "event_id": str(event.id), "event_status": event.status},
        status=status.HTTP_202_ACCEPTED,
    )
