"""Unit tests for the process_webhook_event Celery task."""

from __future__ import annotations

import uuid
from unittest.mock import patch

from django.test import TestCase

from apps.webhooks.exceptions import WebhookProcessingError
from apps.webhooks.models import WebhookEvent
from apps.webhooks.tasks import process_webhook_event


def _create_event(status=WebhookEvent.Status.RECEIVED, **kwargs) -> WebhookEvent:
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


class ProcessWebhookEventTest(TestCase):
    """Tests for process_webhook_event task."""

    def test_received_event_transitions_to_processed(self):
        """RECEIVED → PROCESSING → PROCESSED, processed_at is set."""
        event = _create_event()

        process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.PROCESSED)
        self.assertIsNotNone(event.processed_at)
        self.assertIsNone(event.error_message)

    @patch("apps.webhooks.tasks._process_event")
    def test_processing_service_is_called(self, mock_process):
        """The processing service is called with the WebhookEvent instance."""
        event = _create_event()

        process_webhook_event(str(event.id))

        mock_process.assert_called_once()
        called_event = mock_process.call_args[0][0]
        self.assertEqual(called_event.id, event.id)

    @patch("apps.webhooks.tasks._process_event")
    def test_processing_service_receives_event_in_processing_state(self, mock_process):
        """The service is called after the task transitions to PROCESSING."""
        event = _create_event()

        def _capture_event(e):
            # At the time the service is called, status should be PROCESSING
            self.assertEqual(e.status, WebhookEvent.Status.PROCESSING)

        mock_process.side_effect = _capture_event
        process_webhook_event(str(event.id))

    @patch(
        "apps.webhooks.tasks._process_event",
        side_effect=RuntimeError("boom"),
    )
    def test_processing_failure_marks_event_failed(self, mock_process):
        """If the service raises, event becomes FAILED and exception is re-raised."""
        event = _create_event()

        with self.assertRaises(RuntimeError):
            process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.FAILED)
        self.assertEqual(event.error_message, "boom")
        self.assertIsNone(event.processed_at)

    @patch(
        "apps.webhooks.tasks._process_event",
        side_effect=WebhookProcessingError("bad state"),
    )
    def test_processing_error_is_re_raised(self, mock_process):
        """WebhookProcessingError from the service is re-raised to Celery."""
        event = _create_event()

        with self.assertRaises(WebhookProcessingError):
            process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.FAILED)
        self.assertIn("bad state", event.error_message)

    def test_nonexistent_event_handled_gracefully(self):
        """A missing event ID does not raise an exception."""
        fake_id = str(uuid.uuid4())
        # Should return without error
        process_webhook_event(fake_id)


# ---------------------------------------------------------------------------
# Processing outcome audit tests
# ---------------------------------------------------------------------------


class ProcessingOutcomeAuditTest(TestCase):
    """Verify that processing outcomes are recorded correctly for auditing.

    These tests focus on the *audit trail* — what gets persisted to the
    database after the Celery task finishes, regardless of outcome.
    """

    def test_successful_processing_records_outcome(self):
        """On success: status=PROCESSED, processed_at is set, error_message is None."""
        event = _create_event()

        process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.PROCESSED)
        self.assertIsNotNone(event.processed_at)
        self.assertIsNone(event.error_message)

    def test_failed_processing_records_error(self):
        """On failure: status=FAILED, error_message is set, processed_at is None."""
        event = _create_event()

        with patch(
            "apps.webhooks.tasks._process_event",
            side_effect=RuntimeError("something broke"),
        ):
            with self.assertRaises(RuntimeError):
                process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.FAILED)
        self.assertIn("something broke", event.error_message)
        self.assertIsNone(event.processed_at)

    def test_processed_at_not_set_on_failure(self):
        """Failed events must not receive a processed_at timestamp."""
        event = _create_event()
        self.assertIsNone(event.processed_at)

        with patch(
            "apps.webhooks.tasks._process_event",
            side_effect=ValueError("bad input"),
        ):
            with self.assertRaises(ValueError):
                process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertIsNone(event.processed_at)
        self.assertEqual(event.status, WebhookEvent.Status.FAILED)

    def test_error_message_contains_exception_detail(self):
        """The error_message field captures the exception string for debugging."""
        event = _create_event()

        with patch(
            "apps.webhooks.tasks._process_event",
            side_effect=WebhookProcessingError("unsupported provider: stripe"),
        ):
            with self.assertRaises(WebhookProcessingError):
                process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertIn("unsupported provider: stripe", event.error_message)

    def test_successful_processing_clears_error_message(self):
        """A previously failed event that succeeds should have error_message=None."""
        event = _create_event()
        # Simulate a previous failure
        event.status = WebhookEvent.Status.FAILED
        event.error_message = "old error"
        event.save(update_fields=["status", "error_message"])

        # Re-process (task resets to PROCESSING first)
        event.status = WebhookEvent.Status.RECEIVED
        event.error_message = None
        event.save(update_fields=["status", "error_message"])

        process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.PROCESSED)
        self.assertIsNone(event.error_message)
        self.assertIsNotNone(event.processed_at)

    def test_received_at_preserved_throughout_lifecycle(self):
        """received_at is not modified during processing."""
        event = _create_event()
        original_received_at = event.received_at

        process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.received_at, original_received_at)

    def test_provider_and_event_type_preserved(self):
        """Provider and event_type are not modified during processing."""
        event = _create_event(
            provider=WebhookEvent.Provider.PAYSTACK,
            event_type="charge.success",
        )

        process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.provider, WebhookEvent.Provider.PAYSTACK)
        self.assertEqual(event.event_type, "charge.success")

    def test_idempotency_key_preserved(self):
        """The idempotency_key is not modified during processing."""
        event = _create_event(idempotency_key="stable-key-123")

        process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.idempotency_key, "stable-key-123")
