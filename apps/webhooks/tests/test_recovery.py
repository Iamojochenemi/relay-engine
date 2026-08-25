"""Unit tests for apps.webhooks.services.recovery."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.webhooks.exceptions import WebhookRecoveryError
from apps.webhooks.models import WebhookEvent
from apps.webhooks.services.recovery import recover_and_dispatch, recover_webhook_event


def _create_event(status=WebhookEvent.Status.DEAD_LETTER, **kwargs) -> WebhookEvent:
    """Create a minimal WebhookEvent for testing."""
    defaults = {
        "provider": WebhookEvent.Provider.PAYSTACK,
        "event_type": "charge.success",
        "idempotency_key": uuid.uuid4().hex,
        "payload": {"event": "charge.success", "data": {"id": 1}},
        "status": status,
    }
    defaults.update(kwargs)
    return WebhookEvent.objects.create(**defaults)


class RecoverWebhookEventTest(TestCase):
    """Tests for the recover_webhook_event service function."""

    # --- Successful recovery ---

    def test_dead_letter_event_is_recovered(self):
        """A DEAD_LETTER event is recovered to RECEIVED state."""
        event = _create_event(
            retry_count=3,
            error_message="timeout",
            failed_at=timezone.now(),
        )

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.RECEIVED)

    def test_retry_count_reset_to_zero(self):
        """Recovery resets retry_count to 0."""
        event = _create_event(retry_count=5)

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertEqual(event.retry_count, 0)

    def test_error_message_cleared(self):
        """Recovery clears error_message to None."""
        event = _create_event(error_message="connection refused")

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertIsNone(event.error_message)

    def test_failed_at_cleared(self):
        """Recovery clears failed_at to None."""
        event = _create_event(failed_at=timezone.now())

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertIsNone(event.failed_at)

    def test_processed_at_remains_none(self):
        """processed_at should remain None after recovery."""
        event = _create_event(
            failed_at=timezone.now(),
            error_message="timeout",
            retry_count=3,
        )
        # Ensure processed_at is None (it should be by default)
        self.assertIsNone(event.processed_at)

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertIsNone(event.processed_at)

    # --- Rejection of non-dead-letter states ---

    def test_received_event_is_rejected(self):
        """A RECEIVED event cannot be recovered."""
        event = _create_event(status=WebhookEvent.Status.RECEIVED)

        with self.assertRaises(WebhookRecoveryError) as ctx:
            recover_webhook_event(event)

        self.assertIn("received", str(ctx.exception))
        self.assertIn(str(event.id), str(ctx.exception))

    def test_processing_event_is_rejected(self):
        """A PROCESSING event cannot be recovered."""
        event = _create_event(status=WebhookEvent.Status.PROCESSING)

        with self.assertRaises(WebhookRecoveryError):
            recover_webhook_event(event)

    def test_processed_event_is_rejected(self):
        """A PROCESSED event cannot be recovered."""
        event = _create_event(status=WebhookEvent.Status.PROCESSED)

        with self.assertRaises(WebhookRecoveryError):
            recover_webhook_event(event)

    def test_failed_event_is_rejected(self):
        """A FAILED event cannot be recovered (only DEAD_LETTER)."""
        event = _create_event(status=WebhookEvent.Status.FAILED)

        with self.assertRaises(WebhookRecoveryError):
            recover_webhook_event(event)

    def test_error_message_includes_current_status(self):
        """The error message includes the current status for debugging."""
        event = _create_event(status=WebhookEvent.Status.PROCESSED)

        with self.assertRaises(WebhookRecoveryError) as ctx:
            recover_webhook_event(event)

        self.assertIn("processed", str(ctx.exception))

    # --- Preservation of original webhook data ---

    def test_provider_preserved_after_recovery(self):
        """Provider is not modified during recovery."""
        event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.success",
        )

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertEqual(event.provider, WebhookEvent.Provider.FLUTTERWAVE)

    def test_event_type_preserved_after_recovery(self):
        """event_type is not modified during recovery."""
        event = _create_event(event_type="payment.failed")

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertEqual(event.event_type, "payment.failed")

    def test_payload_preserved_after_recovery(self):
        """The original payload is not modified during recovery."""
        payload = {"event": "charge.success", "data": {"id": 42, "amount": 5000}}
        event = _create_event(payload=payload)

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertEqual(event.payload, payload)

    def test_idempotency_key_preserved_after_recovery(self):
        """The idempotency_key is not modified during recovery."""
        event = _create_event(idempotency_key="stable-key-456")

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertEqual(event.idempotency_key, "stable-key-456")

    def test_provider_event_id_preserved_after_recovery(self):
        """The provider_event_id is not modified during recovery."""
        event = _create_event(provider_event_id="psk_evt_789")

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertEqual(event.provider_event_id, "psk_evt_789")

    def test_received_at_preserved_after_recovery(self):
        """received_at is not modified during recovery."""
        event = _create_event()
        original_received_at = event.received_at

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertEqual(event.received_at, original_received_at)

    # --- Full field reset verification ---

    def test_all_error_fields_reset_to_clean_state(self):
        """All error-related fields are reset to their clean defaults."""
        now = timezone.now()
        event = _create_event(
            retry_count=10,
            error_message="permanent failure",
            failed_at=now,
            processed_at=now - timedelta(hours=1),
        )

        recover_webhook_event(event)

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.RECEIVED)
        self.assertEqual(event.retry_count, 0)
        self.assertIsNone(event.error_message)
        self.assertIsNone(event.failed_at)
        self.assertIsNone(event.processed_at)

    def test_recovery_persists_to_database(self):
        """Recovery changes are persisted to the database."""
        event = _create_event(
            retry_count=3,
            error_message="timeout",
            failed_at=timezone.now(),
        )

        recover_webhook_event(event)

        # Verify from a fresh query
        fresh_event = WebhookEvent.objects.get(pk=event.id)
        self.assertEqual(fresh_event.status, WebhookEvent.Status.RECEIVED)
        self.assertEqual(fresh_event.retry_count, 0)
        self.assertIsNone(fresh_event.error_message)
        self.assertIsNone(fresh_event.failed_at)


# ---------------------------------------------------------------------------
# recover_and_dispatch orchestration tests
# ---------------------------------------------------------------------------


class RecoverAndDispatchTest(TestCase):
    """Tests for the recover_and_dispatch orchestration function."""

    @patch("apps.webhooks.tasks.process_webhook_event")
    def test_successful_recovery_dispatches_task(self, mock_task):
        """A DEAD_LETTER event is recovered and the Celery task is dispatched."""
        event = _create_event(
            retry_count=3,
            error_message="timeout",
            failed_at=timezone.now(),
        )

        recover_and_dispatch(event)

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.RECEIVED)
        self.assertEqual(event.retry_count, 0)
        self.assertIsNone(event.error_message)
        self.assertIsNone(event.failed_at)
        mock_task.delay.assert_called_once_with(str(event.id))

    @patch("apps.webhooks.tasks.process_webhook_event")
    def test_correct_event_id_passed_to_delay(self, mock_task):
        """The exact event UUID is passed as a string to .delay()."""
        event = _create_event()

        recover_and_dispatch(event)

        args, kwargs = mock_task.delay.call_args
        self.assertEqual(args[0], str(event.id))
        self.assertEqual(len(args), 1)
        self.assertEqual(kwargs, {})

    @patch("apps.webhooks.tasks.process_webhook_event")
    def test_recovery_failure_prevents_dispatch(self, mock_task):
        """If recovery raises, the Celery task is never dispatched."""
        event = _create_event(status=WebhookEvent.Status.RECEIVED)

        with self.assertRaises(WebhookRecoveryError):
            recover_and_dispatch(event)

        mock_task.delay.assert_not_called()

    @patch("apps.webhooks.tasks.process_webhook_event")
    def test_event_is_persisted_before_dispatch(self, mock_task):
        """Recovery changes are saved to the DB before .delay() is called."""
        call_order = []

        def _track_delay(event_id):
            call_order.append("delay")
            # At this point, the event should already be RECEIVED in the DB
            from apps.webhooks.models import WebhookEvent as WE

            ev = WE.objects.get(pk=event_id)
            call_order.append(f"status={ev.status}")

        mock_task.delay.side_effect = _track_delay

        event = _create_event(
            retry_count=5,
            error_message="connection lost",
            failed_at=timezone.now(),
        )

        recover_and_dispatch(event)

        self.assertEqual(call_order[0], "delay")
        self.assertEqual(call_order[1], "status=received")

    @patch("apps.webhooks.tasks.process_webhook_event")
    def test_preserves_original_webhook_data(self, mock_task):
        """Recovery + dispatch does not alter provider, payload, or keys."""
        payload = {"event": "charge.success", "data": {"id": 99}}
        event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.success",
            idempotency_key="orig-key",
            provider_event_id="fw_evt_123",
            payload=payload,
            retry_count=4,
            error_message="timeout",
            failed_at=timezone.now(),
        )

        recover_and_dispatch(event)

        event.refresh_from_db()
        self.assertEqual(event.provider, WebhookEvent.Provider.FLUTTERWAVE)
        self.assertEqual(event.event_type, "charge.success")
        self.assertEqual(event.idempotency_key, "orig-key")
        self.assertEqual(event.provider_event_id, "fw_evt_123")
        self.assertEqual(event.payload, payload)
        mock_task.delay.assert_called_once_with(str(event.id))
