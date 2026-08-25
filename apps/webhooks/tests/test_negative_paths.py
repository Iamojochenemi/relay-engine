"""Provider-agnostic negative-path and smoke tests for RelayEngine.

End-to-end tests proving that the full processing pipeline handles
unsupported event types, unsupported providers, and happy paths correctly
through the real Celery task, and that the ingestion endpoint returns
fast acceptance before asynchronous processing.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import uuid
from unittest.mock import patch

from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from apps.webhooks.exceptions import (
    RetryableWebhookError,
    WebhookProcessingError,
)
from apps.webhooks.models import TransactionRecord, WebhookEvent
from apps.webhooks.tasks import MAX_RETRIES, process_webhook_event as task_process


PAYSTACK_SECRET = "sk_test_negative_path_key"
FLUTTERWAVE_SECRET = "FLWSECK-neg-path-hash"


def _create_event(**kwargs) -> WebhookEvent:
    """Create a WebhookEvent with sensible defaults."""
    defaults = {
        "provider": WebhookEvent.Provider.PAYSTACK,
        "event_type": "charge.success",
        "idempotency_key": uuid.uuid4().hex,
        "payload": {"event": "charge.success", "data": {"id": 1}},
        "status": WebhookEvent.Status.RECEIVED,
    }
    defaults.update(kwargs)
    return WebhookEvent.objects.create(**defaults)


def _compute_paystack_signature(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha512).hexdigest()


def _compute_flutterwave_signature(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


# ---------------------------------------------------------------------------
# 1. Unsupported event type for a supported provider — permanent failure
# ---------------------------------------------------------------------------


class UnsupportedPaystackEventTypeTest(TestCase):
    """An unsupported event type for Paystack is rejected as a permanent failure."""

    def test_unsupported_event_type_reaches_failed_status(self):
        """A Paystack event with an unregistered event_type ends up FAILED."""
        event = _create_event(
            event_type="payment.failed",
            payload={"event": "payment.failed", "data": {"id": 99}},
        )

        with self.assertRaises(WebhookProcessingError):
            task_process(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.FAILED)
        self.assertEqual(event.retry_count, 0)
        self.assertIsNotNone(event.failed_at)
        self.assertIsNone(event.processed_at)

    def test_error_message_records_missing_handler(self):
        """The error message identifies the unsupported event type and provider."""
        event = _create_event(
            event_type="payment.failed",
            payload={"event": "payment.failed", "data": {"id": 99}},
        )

        with self.assertRaises(WebhookProcessingError):
            task_process(str(event.id))

        event.refresh_from_db()
        self.assertIn("payment.failed", event.error_message)
        self.assertIn("paystack", event.error_message)

    def test_no_transaction_record_created(self):
        """No TransactionRecord is created for an unsupported event type."""
        event = _create_event(
            event_type="payment.failed",
            payload={"event": "payment.failed", "data": {"id": 99}},
        )

        with self.assertRaises(WebhookProcessingError):
            task_process(str(event.id))

        self.assertEqual(TransactionRecord.objects.count(), 0)

    def test_does_not_retry(self):
        """Unsupported event type is a permanent failure, not retryable."""
        event = _create_event(
            event_type="payment.failed",
            payload={"event": "payment.failed", "data": {"id": 99}},
        )

        with self.assertRaises(WebhookProcessingError):
            task_process(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.retry_count, 0)
        self.assertEqual(event.status, WebhookEvent.Status.FAILED)


class UnsupportedFlutterwaveEventTypeTest(TestCase):
    """An unsupported event type for Flutterwave is rejected as a permanent failure."""

    def test_unsupported_event_type_reaches_failed_status(self):
        """A Flutterwave event with an unregistered event_type ends up FAILED."""
        event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="transfer.completed",
            payload={
                "id": "wbk_test",
                "type": "transfer.completed",
                "data": {"id": "trf_99"},
            },
        )

        with self.assertRaises(WebhookProcessingError):
            task_process(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.FAILED)
        self.assertEqual(event.retry_count, 0)
        self.assertIsNotNone(event.failed_at)
        self.assertIsNone(event.processed_at)

    def test_error_message_records_missing_handler(self):
        """The error message identifies the unsupported event type and provider."""
        event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="transfer.completed",
            payload={
                "id": "wbk_test",
                "type": "transfer.completed",
                "data": {"id": "trf_99"},
            },
        )

        with self.assertRaises(WebhookProcessingError):
            task_process(str(event.id))

        event.refresh_from_db()
        self.assertIn("transfer.completed", event.error_message)
        self.assertIn("flutterwave", event.error_message)

    def test_no_transaction_record_created(self):
        """No TransactionRecord is created for an unsupported event type."""
        event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="transfer.completed",
            payload={
                "id": "wbk_test",
                "type": "transfer.completed",
                "data": {"id": "trf_99"},
            },
        )

        with self.assertRaises(WebhookProcessingError):
            task_process(str(event.id))

        self.assertEqual(TransactionRecord.objects.count(), 0)


# ---------------------------------------------------------------------------
# 2. Unsupported provider — cannot silently succeed
# ---------------------------------------------------------------------------


class UnsupportedProviderTest(TestCase):
    """An unrecognized provider cannot succeed through the processing pipeline."""

    def test_unsupported_provider_reaches_failed_status(self):
        """A WebhookEvent with an unrecognized provider ends up FAILED."""
        event = _create_event(
            provider="stripe",
            event_type="payment_intent.succeeded",
            payload={"type": "payment_intent.succeeded", "data": {"id": "pi_99"}},
        )

        with self.assertRaises(WebhookProcessingError):
            task_process(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.FAILED)
        self.assertEqual(event.retry_count, 0)
        self.assertIsNotNone(event.failed_at)
        self.assertIsNone(event.processed_at)

    def test_error_message_records_provider_name(self):
        """The error message includes the unsupported provider name."""
        event = _create_event(
            provider="stripe",
            event_type="payment_intent.succeeded",
            payload={"type": "payment_intent.succeeded", "data": {"id": "pi_99"}},
        )

        with self.assertRaises(WebhookProcessingError):
            task_process(str(event.id))

        event.refresh_from_db()
        self.assertIn("stripe", event.error_message)

    def test_no_transaction_record_created(self):
        """No TransactionRecord is created for an unsupported provider."""
        event = _create_event(
            provider="stripe",
            event_type="payment_intent.succeeded",
            payload={"type": "payment_intent.succeeded", "data": {"id": "pi_99"}},
        )

        with self.assertRaises(WebhookProcessingError):
            task_process(str(event.id))

        self.assertEqual(TransactionRecord.objects.count(), 0)

    def test_does_not_retry(self):
        """Unsupported provider is a permanent failure, not retryable."""
        event = _create_event(
            provider="stripe",
            event_type="payment_intent.succeeded",
            payload={"type": "payment_intent.succeeded", "data": {"id": "pi_99"}},
        )

        with self.assertRaises(WebhookProcessingError):
            task_process(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.retry_count, 0)


# ---------------------------------------------------------------------------
# 3. Ingestion endpoint — fast acceptance before async processing
# ---------------------------------------------------------------------------


class IngestionEndpointAcceptanceTest(TransactionTestCase):
    """The ingestion endpoint returns acceptance before async processing."""

    def setUp(self):
        self.client = APIClient()
        self.patcher = patch.dict(
            os.environ,
            {
                "PAYSTACK_SECRET_KEY": PAYSTACK_SECRET,
                "FLUTTERWAVE_SECRET_HASH": FLUTTERWAVE_SECRET,
            },
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    @patch("apps.webhooks.views.process_webhook_event")
    def test_paystack_returns_202_while_event_still_received(self, mock_task):
        """Paystack endpoint returns 202 while event is still RECEIVED."""
        body = json.dumps(
            {"event": "charge.success", "data": {"id": 1}},
            separators=(",", ":"),
        ).encode("utf-8")
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)

        response = self.client.post(
            "/api/v1/webhooks/paystack/",
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data["status"], "accepted")
        self.assertIn("event_id", response.data)

        event = WebhookEvent.objects.get()
        self.assertEqual(event.status, WebhookEvent.Status.RECEIVED)
        self.assertIsNone(event.processed_at)
        self.assertIsNone(event.error_message)
        mock_task.delay.assert_called_once()

    @patch("apps.webhooks.views.process_webhook_event")
    def test_flutterwave_returns_202_while_event_still_received(self, mock_task):
        """Flutterwave endpoint returns 202 while event is still RECEIVED."""
        body = json.dumps(
            {"id": "wbk_test", "type": "charge.completed", "data": {"id": "chg_1"}},
            separators=(",", ":"),
        ).encode("utf-8")
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, body)

        response = self.client.post(
            "/api/v1/webhooks/flutterwave/",
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data["status"], "accepted")
        self.assertIn("event_id", response.data)

        event = WebhookEvent.objects.get()
        self.assertEqual(event.status, WebhookEvent.Status.RECEIVED)
        self.assertIsNone(event.processed_at)
        self.assertIsNone(event.error_message)
        mock_task.delay.assert_called_once()


# ---------------------------------------------------------------------------
# 4. Happy-path smoke tests
# ---------------------------------------------------------------------------


class PaystackChargeSuccessSmokeTest(TestCase):
    """Paystack charge.success processes successfully end-to-end."""

    def test_charge_success_reaches_processed_with_transaction_record(self):
        """A Paystack charge.success reaches PROCESSED and creates a TransactionRecord."""
        event = _create_event(
            payload={
                "event": "charge.success",
                "data": {
                    "id": 42,
                    "reference": "ref_smoke_ps",
                    "amount": 10000,
                    "currency": "NGN",
                },
            },
        )

        task_process(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.PROCESSED)
        self.assertIsNotNone(event.processed_at)
        self.assertIsNone(event.error_message)
        self.assertIsNone(event.failed_at)

        record = TransactionRecord.objects.get()
        self.assertEqual(record.provider, "paystack")
        self.assertEqual(record.provider_event_id, "42")
        self.assertEqual(record.reference, "ref_smoke_ps")
        self.assertEqual(record.amount, 10000)
        self.assertEqual(record.currency, "NGN")
        self.assertEqual(record.webhook_event_id, event.id)


class FlutterwaveChargeCompletedSmokeTest(TestCase):
    """Flutterwave charge.completed processes successfully end-to-end."""

    def test_charge_completed_reaches_processed_with_transaction_record(self):
        """A Flutterwave charge.completed reaches PROCESSED and creates a TransactionRecord."""
        event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.completed",
            payload={
                "id": "wbk_smoke",
                "type": "charge.completed",
                "data": {
                    "id": "chg_smoke_42",
                    "reference": "ref_smoke_fw",
                    "amount": 2500,
                    "currency": "KES",
                },
            },
        )

        task_process(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.PROCESSED)
        self.assertIsNotNone(event.processed_at)
        self.assertIsNone(event.error_message)
        self.assertIsNone(event.failed_at)

        record = TransactionRecord.objects.get()
        self.assertEqual(record.provider, "flutterwave")
        self.assertEqual(record.provider_event_id, "chg_smoke_42")
        self.assertEqual(record.reference, "ref_smoke_fw")
        self.assertEqual(record.amount, 2500)
        self.assertEqual(record.currency, "KES")
        self.assertEqual(record.webhook_event_id, event.id)


# ---------------------------------------------------------------------------
# 5. Retry and dead-letter behavior — unaffected
# ---------------------------------------------------------------------------


class RetryBehaviorUnchangedTest(TestCase):
    """Existing retry and dead-letter behavior is unaffected by negative-path changes."""

    def test_retryable_error_still_triggers_retry(self):
        """RetryableWebhookError still triggers Celery retry."""
        event = _create_event()

        with patch(
            "apps.webhooks.tasks._process_event",
            side_effect=RetryableWebhookError("timeout"),
        ):
            with patch("apps.webhooks.tasks.process_webhook_event.retry") as mock_retry:
                mock_retry.side_effect = Exception("retry scheduled")
                with self.assertRaises(Exception):
                    task_process(str(event.id))
                mock_retry.assert_called_once()

    def test_exhausted_retries_still_mark_dead_letter(self):
        """Exhausted retries still produce DEAD_LETTER status."""
        event = _create_event(retry_count=MAX_RETRIES - 1)

        with patch(
            "apps.webhooks.tasks._process_event",
            side_effect=RetryableWebhookError("timeout"),
        ):
            task_process(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.DEAD_LETTER)
        self.assertEqual(event.retry_count, MAX_RETRIES)
        self.assertIsNotNone(event.failed_at)
        self.assertIn("timeout", event.error_message)

    def test_permanent_error_still_marks_failed_not_dead_letter(self):
        """Non-retryable errors produce FAILED, not DEAD_LETTER."""
        event = _create_event()

        with patch(
            "apps.webhooks.tasks._process_event",
            side_effect=WebhookProcessingError("permanent failure"),
        ):
            with self.assertRaises(WebhookProcessingError):
                task_process(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.FAILED)
        self.assertEqual(event.retry_count, 0)
        self.assertIsNotNone(event.failed_at)
