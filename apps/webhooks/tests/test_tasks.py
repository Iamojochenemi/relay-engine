"""Unit tests for the process_webhook_event Celery task."""

from __future__ import annotations

import uuid
from unittest.mock import patch, MagicMock

from django.test import TestCase

from apps.webhooks.exceptions import RetryableWebhookError, WebhookProcessingError
from apps.webhooks.models import WebhookEvent
from apps.webhooks.tasks import MAX_RETRIES, process_webhook_event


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

    def test_retry_count_defaults_to_zero(self):
        """New events have retry_count=0."""
        event = _create_event()
        self.assertEqual(event.retry_count, 0)

    def test_failed_at_not_set_on_success(self):
        """Successful processing does not set failed_at."""
        event = _create_event()

        process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertIsNone(event.failed_at)

    def test_dead_letter_status_exists(self):
        """The DEAD_LETTER status choice is available."""
        self.assertEqual(WebhookEvent.Status.DEAD_LETTER, "dead_letter")


# ---------------------------------------------------------------------------
# Retry behavior tests
# ---------------------------------------------------------------------------


class RetryableErrorTest(TestCase):
    """Tests for RetryableWebhookError triggering Celery retries."""

    @patch("apps.webhooks.tasks._process_event")
    def test_retryable_error_triggers_retry(self, mock_process):
        """RetryableWebhookError triggers self.retry() on the task."""
        mock_process.side_effect = RetryableWebhookError("timeout")
        event = _create_event()

        # Mock the Celery task's retry method to prevent actual retry
        with patch("apps.webhooks.tasks.process_webhook_event.retry") as mock_retry:
            mock_retry.side_effect = Exception("retry scheduled")
            with self.assertRaises(Exception):
                process_webhook_event(str(event.id))

            mock_retry.assert_called_once()
            # Verify countdown was passed (exponential backoff)
            call_kwargs = mock_retry.call_args
            self.assertIn("countdown", call_kwargs.kwargs)
            self.assertGreater(call_kwargs.kwargs["countdown"], 0)

    @patch("apps.webhooks.tasks._process_event")
    def test_retryable_error_increments_retry_count(self, mock_process):
        """RetryableWebhookError increments retry_count."""
        mock_process.side_effect = RetryableWebhookError("timeout")
        event = _create_event()

        with patch("apps.webhooks.tasks.process_webhook_event.retry") as mock_retry:
            mock_retry.side_effect = Exception("retry scheduled")
            with self.assertRaises(Exception):
                process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.retry_count, 1)
        self.assertEqual(event.error_message, "timeout")

    @patch("apps.webhooks.tasks._process_event")
    def test_retryable_error_preserves_event(self, mock_process):
        """Event remains persisted during retries with no duplicates."""
        mock_process.side_effect = RetryableWebhookError("timeout")
        event = _create_event()
        original_id = event.id

        with patch("apps.webhooks.tasks.process_webhook_event.retry") as mock_retry:
            mock_retry.side_effect = Exception("retry scheduled")
            with self.assertRaises(Exception):
                process_webhook_event(str(event.id))

        # Same event, still in DB, no duplicates
        self.assertEqual(WebhookEvent.objects.count(), 1)
        refreshed = WebhookEvent.objects.get(pk=original_id)
        self.assertEqual(refreshed.status, WebhookEvent.Status.PROCESSING)
        self.assertIsNotNone(refreshed.error_message)

    @patch("apps.webhooks.tasks._process_event")
    def test_retry_count_reaches_max_marks_dead_letter(self, mock_process):
        """When retry_count >= MAX_RETRIES, event becomes DEAD_LETTER."""
        mock_process.side_effect = RetryableWebhookError("timeout")
        # Pre-set retry_count to MAX_RETRIES - 1 so next failure exhausts retries
        event = _create_event(retry_count=MAX_RETRIES - 1)

        process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.DEAD_LETTER)
        self.assertEqual(event.retry_count, MAX_RETRIES)
        self.assertIsNotNone(event.failed_at)
        self.assertEqual(event.error_message, "timeout")

    @patch("apps.webhooks.tasks._process_event")
    def test_dead_letter_does_not_call_retry(self, mock_process):
        """Exhausted retries do not call self.retry()."""
        mock_process.side_effect = RetryableWebhookError("timeout")
        event = _create_event(retry_count=MAX_RETRIES - 1)

        with patch("apps.webhooks.tasks.process_webhook_event.retry") as mock_retry:
            process_webhook_event(str(event.id))
            mock_retry.assert_not_called()


# ---------------------------------------------------------------------------
# Permanent failure tests
# ---------------------------------------------------------------------------


class PermanentFailureTest(TestCase):
    """Tests for non-retryable permanent failures."""

    @patch("apps.webhooks.tasks._process_event")
    def test_webhook_processing_error_is_permanent(self, mock_process):
        """WebhookProcessingError is treated as permanent, no retry."""
        mock_process.side_effect = WebhookProcessingError("unsupported provider")
        event = _create_event()

        with patch("apps.webhooks.tasks.process_webhook_event.retry") as mock_retry:
            with self.assertRaises(WebhookProcessingError):
                process_webhook_event(str(event.id))
            mock_retry.assert_not_called()

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.FAILED)
        self.assertIsNotNone(event.failed_at)
        self.assertEqual(event.retry_count, 0)  # No retries consumed

    @patch("apps.webhooks.tasks._process_event")
    def test_runtime_error_is_permanent(self, mock_process):
        """RuntimeError is treated as permanent, no retry."""
        mock_process.side_effect = RuntimeError("unexpected")
        event = _create_event()

        with patch("apps.webhooks.tasks.process_webhook_event.retry") as mock_retry:
            with self.assertRaises(RuntimeError):
                process_webhook_event(str(event.id))
            mock_retry.assert_not_called()

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.FAILED)
        self.assertIsNotNone(event.failed_at)
        self.assertEqual(event.retry_count, 0)

    @patch("apps.webhooks.tasks._process_event")
    def test_permanent_error_records_error_message(self, mock_process):
        """Permanent failure records the error message."""
        mock_process.side_effect = WebhookProcessingError("bad data")
        event = _create_event()

        with self.assertRaises(WebhookProcessingError):
            process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertIn("bad data", event.error_message)


# ---------------------------------------------------------------------------
# Success after retry tests
# ---------------------------------------------------------------------------


class SuccessAfterRetryTest(TestCase):
    """Tests for successful processing after transient failures."""

    @patch("apps.webhooks.tasks._process_event")
    def test_success_after_retryable_failure(self, mock_process):
        """Failure then success: event ends as PROCESSED."""
        event = _create_event()

        # Simulate: first call fails with retryable error,
        # but the task is re-invoked and succeeds.
        # We test the SUCCESS path directly (simulating a fresh task invocation
        # after a retry was scheduled).
        event.status = WebhookEvent.Status.PROCESSING
        event.retry_count = 1
        event.error_message = "previous timeout"
        event.save(update_fields=["status", "retry_count", "error_message"])

        # Now process successfully
        process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.PROCESSED)
        self.assertIsNotNone(event.processed_at)
        self.assertIsNone(event.error_message)
        self.assertEqual(event.retry_count, 1)  # Preserved for audit

    @patch("apps.webhooks.tasks._process_event")
    def test_success_clears_error_message(self, mock_process):
        """Successful processing clears the previous error_message."""
        event = _create_event()
        event.status = WebhookEvent.Status.PROCESSING
        event.error_message = "old transient error"
        event.retry_count = 2
        event.save(update_fields=["status", "error_message", "retry_count"])

        process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.PROCESSED)
        self.assertIsNone(event.error_message)

    @patch("apps.webhooks.tasks._process_event")
    def test_success_does_not_set_failed_at(self, mock_process):
        """Successful processing does not set failed_at."""
        event = _create_event()

        process_webhook_event(str(event.id))

        event.refresh_from_db()
        self.assertIsNone(event.failed_at)


# ---------------------------------------------------------------------------
# Backoff configuration tests
# ---------------------------------------------------------------------------


class BackoffConfigurationTest(TestCase):
    """Tests for retry backoff calculation."""

    @patch("apps.webhooks.tasks._process_event")
    def test_exponential_backoff_countdown(self, mock_process):
        """Retry countdown uses exponential backoff."""
        mock_process.side_effect = RetryableWebhookError("timeout")

        # Test each retry level
        from apps.webhooks.tasks import RETRY_BACKOFF_BASE

        for attempt in range(1, MAX_RETRIES + 1):
            event = _create_event(retry_count=attempt - 1)

            with patch("apps.webhooks.tasks.process_webhook_event.retry") as mock_retry:
                if attempt < MAX_RETRIES:
                    mock_retry.side_effect = Exception("retry scheduled")
                    with self.assertRaises(Exception):
                        process_webhook_event(str(event.id))
                    expected_countdown = RETRY_BACKOFF_BASE * (2 ** (attempt - 1))
                    actual_countdown = mock_retry.call_args.kwargs["countdown"]
                    self.assertEqual(
                        actual_countdown,
                        expected_countdown,
                        f"Attempt {attempt}: expected countdown {expected_countdown}, "
                        f"got {actual_countdown}",
                    )
                else:
                    # Last attempt exhausts retries → DEAD_LETTER, no retry
                    process_webhook_event(str(event.id))
                    mock_retry.assert_not_called()

    def test_max_retries_is_configurable(self):
        """MAX_RETRIES is a module-level constant."""
        self.assertIsInstance(MAX_RETRIES, int)
        self.assertGreater(MAX_RETRIES, 0)
