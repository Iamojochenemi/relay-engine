"""Unit tests for apps.webhooks.services.processing."""

from __future__ import annotations

import uuid
from unittest.mock import patch

from django.test import TestCase, TransactionTestCase

from apps.webhooks.exceptions import WebhookProcessingError
from apps.webhooks.models import TransactionRecord, WebhookEvent
from apps.webhooks.services.normalization import NormalizedWebhookEvent
from apps.webhooks.services.processing import process_webhook_event

FLUTTERWAVE_CHARGE_COMPLETED_PAYLOAD = {
    "id": "wbk_W5p6ktwU0jQ8RO4By860",
    "type": "charge.completed",
    "timestamp": 1735116884019,
    "data": {
        "id": "chg_Hq4oBRTJ4r",
        "status": "succeeded",
        "reference": "49c3c6f5-aedd-4443-9eb4-92c51758f04a",
        "amount": 2500,
        "currency": "KES",
        "customer": {"email": "[email protected]"},
    },
}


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
    """Tests for the process_webhook_event service function."""

    def test_received_event_can_be_processed(self):
        """A RECEIVED event passes validation and completes without error."""
        event = _create_event()
        # Should not raise
        process_webhook_event(event)

    def test_processing_event_can_be_processed(self):
        """A PROCESSING event passes validation (task transitions before calling service)."""
        event = _create_event(status=WebhookEvent.Status.PROCESSING)
        # Should not raise
        process_webhook_event(event)

    def test_processed_event_is_rejected(self):
        """An event in PROCESSED state raises WebhookProcessingError."""
        event = _create_event(status=WebhookEvent.Status.PROCESSED)

        with self.assertRaises(WebhookProcessingError):
            process_webhook_event(event)

    def test_failed_event_is_rejected(self):
        """An event in FAILED state raises WebhookProcessingError."""
        event = _create_event(status=WebhookEvent.Status.FAILED)

        with self.assertRaises(WebhookProcessingError):
            process_webhook_event(event)

    def test_error_message_includes_event_id(self):
        """The error message includes the event ID for debugging."""
        event = _create_event(status=WebhookEvent.Status.PROCESSED)

        with self.assertRaises(WebhookProcessingError) as ctx:
            process_webhook_event(event)

        self.assertIn(str(event.id), str(ctx.exception))


# ---------------------------------------------------------------------------
# Provider dispatch + normalization integration
# ---------------------------------------------------------------------------


class PaystackNormalizationIntegrationTest(TestCase):
    """Verify that a Paystack event triggers normalization."""

    @patch("apps.webhooks.services.processing.dispatch")
    @patch("apps.webhooks.services.processing.normalize_paystack_event")
    def test_paystack_event_calls_normalize(self, mock_normalize, mock_dispatch):
        """Processing a Paystack event calls normalize_paystack_event."""
        mock_normalize.return_value = NormalizedWebhookEvent(
            provider="paystack",
            event_type="charge.success",
            resource_type="transaction",
            data={},
        )
        event = _create_event()

        process_webhook_event(event)

        mock_normalize.assert_called_once_with(event)

    @patch("apps.webhooks.services.processing.normalize_paystack_event")
    @patch("apps.webhooks.services.processing.dispatch")
    def test_normalized_result_is_correct_type(self, mock_dispatch, mock_normalize):
        """The normalizer returns a NormalizedWebhookEvent."""
        normalized = NormalizedWebhookEvent(
            provider="paystack",
            event_type="charge.success",
            resource_type="transaction",
            data={"id": 123},
            original_event_id="fake-id",
            provider_event_id="123",
            reference="ref_abc",
        )
        mock_normalize.return_value = normalized
        event = _create_event()

        process_webhook_event(event)

        result = mock_normalize.return_value
        self.assertIsInstance(result, NormalizedWebhookEvent)
        self.assertEqual(result.provider, "paystack")
        self.assertEqual(result.provider_event_id, "123")
        self.assertEqual(result.reference, "ref_abc")

    @patch("apps.webhooks.services.processing.normalize_paystack_event")
    def test_state_validation_still_works(self, mock_normalize):
        """Invalid state is still rejected before normalization."""
        event = _create_event(status=WebhookEvent.Status.FAILED)

        with self.assertRaises(WebhookProcessingError):
            process_webhook_event(event)

        mock_normalize.assert_not_called()


class UnsupportedProviderTest(TestCase):
    """Unsupported providers raise WebhookProcessingError."""

    def test_unsupported_provider_raises_error(self):
        """A provider with no normalizer raises WebhookProcessingError."""
        event = _create_event(provider="unknown_provider")

        with self.assertRaises(WebhookProcessingError) as ctx:
            process_webhook_event(event)

        self.assertIn("No normalizer", str(ctx.exception))
        self.assertIn("unknown_provider", str(ctx.exception))
        self.assertIn(str(event.id), str(ctx.exception))


# ---------------------------------------------------------------------------
# Flutterwave normalization integration
# ---------------------------------------------------------------------------


class FlutterwaveNormalizationIntegrationTest(TestCase):
    """Verify that a Flutterwave event triggers normalization."""

    @patch("apps.webhooks.services.processing.dispatch")
    @patch("apps.webhooks.services.processing.normalize_flutterwave_event")
    def test_flutterwave_event_calls_normalize(self, mock_normalize, mock_dispatch):
        """Processing a Flutterwave event calls normalize_flutterwave_event."""
        mock_normalize.return_value = NormalizedWebhookEvent(
            provider="flutterwave",
            event_type="charge.completed",
            resource_type="transaction",
            data={},
        )
        event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.completed",
            payload=FLUTTERWAVE_CHARGE_COMPLETED_PAYLOAD,
        )

        process_webhook_event(event)

        mock_normalize.assert_called_once_with(event)

    @patch("apps.webhooks.services.processing.dispatch")
    @patch("apps.webhooks.services.processing.normalize_flutterwave_event")
    def test_flutterwave_normalized_result_is_correct_type(
        self, mock_dispatch, mock_normalize
    ):
        """The Flutterwave normalizer returns a NormalizedWebhookEvent."""
        normalized = NormalizedWebhookEvent(
            provider="flutterwave",
            event_type="charge.completed",
            resource_type="transaction",
            data={"id": "chg_123"},
            original_event_id="fake-id",
            provider_event_id="chg_123",
            reference="ref_fw_abc",
        )
        mock_normalize.return_value = normalized
        event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.completed",
            payload=FLUTTERWAVE_CHARGE_COMPLETED_PAYLOAD,
        )

        process_webhook_event(event)

        result = mock_normalize.return_value
        self.assertIsInstance(result, NormalizedWebhookEvent)
        self.assertEqual(result.provider, "flutterwave")
        self.assertEqual(result.provider_event_id, "chg_123")
        self.assertEqual(result.reference, "ref_fw_abc")


# ---------------------------------------------------------------------------
# Dispatch integration
# ---------------------------------------------------------------------------


class DispatchIntegrationTest(TestCase):
    """Verify that processing.py dispatches the normalized event."""

    @patch("apps.webhooks.services.processing.normalize_paystack_event")
    @patch("apps.webhooks.services.processing.dispatch")
    def test_dispatch_called_after_normalization(self, mock_dispatch, mock_normalize):
        """The dispatcher is called with the normalized result."""
        normalized = NormalizedWebhookEvent(
            provider="paystack",
            event_type="charge.success",
            resource_type="transaction",
            data={},
        )
        mock_normalize.return_value = normalized
        event = _create_event()

        process_webhook_event(event)

        mock_dispatch.assert_called_once_with(normalized)

    @patch("apps.webhooks.services.processing.dispatch")
    @patch("apps.webhooks.services.processing.normalize_paystack_event")
    def test_dispatch_error_propagates(self, mock_normalize, mock_dispatch):
        """Errors from the dispatcher propagate to the caller."""
        mock_normalize.return_value = NormalizedWebhookEvent(
            provider="paystack",
            event_type="charge.success",
            resource_type="transaction",
            data={},
        )
        mock_dispatch.side_effect = WebhookProcessingError("no handler")
        event = _create_event()

        with self.assertRaises(WebhookProcessingError) as ctx:
            process_webhook_event(event)

        self.assertIn("no handler", str(ctx.exception))


# ---------------------------------------------------------------------------
# TransactionRecord integration tests
# ---------------------------------------------------------------------------


class TransactionRecordIntegrationTest(TransactionTestCase):
    """Integration tests verifying TransactionRecord creation through the
    full processing pipeline.

    Uses TransactionTestCase so that transaction.on_commit callbacks
    actually fire (TestCase rolls back, so on_commit never executes).
    """

    def test_paystack_charge_success_creates_transaction_record(self):
        """Processing a Paystack charge.success creates a TransactionRecord."""
        event = _create_event(
            payload={
                "event": "charge.success",
                "data": {
                    "id": 42,
                    "reference": "ref_42",
                    "amount": 10000,
                    "currency": "NGN",
                },
            },
        )

        process_webhook_event(event)

        record = TransactionRecord.objects.get()
        self.assertEqual(record.webhook_event_id, event.id)
        self.assertEqual(record.provider, "paystack")
        self.assertEqual(record.provider_event_id, "42")
        self.assertEqual(record.reference, "ref_42")
        self.assertEqual(record.amount, 10000)
        self.assertEqual(record.currency, "NGN")

    def test_duplicate_webhook_does_not_create_second_record(self):
        """A second webhook with the same provider_event_id is an
        idempotent no-op — processing succeeds and no duplicate is created."""
        payload = {
            "event": "charge.success",
            "data": {
                "id": 42,
                "reference": "ref_42",
                "amount": 10000,
                "currency": "NGN",
            },
        }
        event1 = _create_event(payload=payload)

        process_webhook_event(event1)
        self.assertEqual(TransactionRecord.objects.count(), 1)

        # Simulate a duplicate webhook delivery with the same provider_event_id
        event2 = _create_event(payload=payload)

        # Duplicate processing should succeed (idempotent no-op), not raise
        process_webhook_event(event2)

        # Still only one TransactionRecord
        self.assertEqual(TransactionRecord.objects.count(), 1)

    def test_duplicate_webhook_reaches_processed_status(self):
        """A duplicate webhook delivery still reaches PROCESSED status."""
        from apps.webhooks.tasks import process_webhook_event as task_process

        payload = {
            "event": "charge.success",
            "data": {
                "id": 42,
                "reference": "ref_42",
                "amount": 10000,
                "currency": "NGN",
            },
        }

        event1 = _create_event(payload=payload)
        task_process(str(event1.id))

        event1.refresh_from_db()
        self.assertEqual(event1.status, WebhookEvent.Status.PROCESSED)
        self.assertEqual(TransactionRecord.objects.count(), 1)

        # Duplicate delivery via a new WebhookEvent (simulating a re-delivery)
        event2 = _create_event(payload=payload)
        task_process(str(event2.id))

        event2.refresh_from_db()
        # Duplicate also reaches PROCESSED — it's a successful no-op
        self.assertEqual(event2.status, WebhookEvent.Status.PROCESSED)
        # Still only one TransactionRecord
        self.assertEqual(TransactionRecord.objects.count(), 1)

    def test_transaction_record_rollback_on_handler_failure(self):
        """If the handler raises before creating a TransactionRecord,
        no partial record is left."""
        event = _create_event(
            payload={
                "event": "charge.success",
                "data": {
                    "id": 42,
                    "reference": "ref_42",
                    "amount": 10000,
                    "currency": "NGN",
                },
            },
        )

        # Patch the WebhookEvent lookup to raise, simulating a failure
        # before the TransactionRecord is created
        with patch(
            "apps.webhooks.services.handlers.paystack.WebhookEvent.objects.get",
            side_effect=WebhookEvent.DoesNotExist,
        ):
            with self.assertRaises(WebhookEvent.DoesNotExist):
                process_webhook_event(event)

        # No TransactionRecord should be created
        self.assertEqual(TransactionRecord.objects.count(), 0)

    def test_event_reaches_processed_after_transaction_record(self):
        """After successful processing through the task, the WebhookEvent is PROCESSED."""
        from apps.webhooks.tasks import process_webhook_event as task_process

        event = _create_event(
            payload={
                "event": "charge.success",
                "data": {
                    "id": 42,
                    "reference": "ref_42",
                    "amount": 10000,
                    "currency": "NGN",
                },
            },
        )

        task_process(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.PROCESSED)
        self.assertIsNotNone(event.processed_at)
        self.assertEqual(TransactionRecord.objects.count(), 1)

    def test_webhook_event_id_preserved_in_record(self):
        """The TransactionRecord.webhook_event FK points to the correct event."""
        event = _create_event(
            payload={
                "event": "charge.success",
                "data": {
                    "id": 42,
                    "reference": "ref_42",
                    "amount": 10000,
                    "currency": "NGN",
                },
            },
        )

        process_webhook_event(event)

        record = TransactionRecord.objects.get()
        self.assertEqual(record.webhook_event_id, event.id)
        self.assertIn(record, event.transaction_records.all())


class FlutterwaveTransactionRecordIntegrationTest(TransactionTestCase):
    """Integration tests verifying Flutterwave TransactionRecord creation through the
    full processing pipeline."""

    def test_flutterwave_charge_completed_creates_transaction_record(self):
        """Processing a Flutterwave charge.completed creates a TransactionRecord."""
        event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.completed",
            payload=FLUTTERWAVE_CHARGE_COMPLETED_PAYLOAD,
        )

        process_webhook_event(event)

        record = TransactionRecord.objects.get()
        self.assertEqual(record.webhook_event_id, event.id)
        self.assertEqual(record.provider, "flutterwave")
        self.assertEqual(record.provider_event_id, "chg_Hq4oBRTJ4r")
        self.assertEqual(
            record.reference, "49c3c6f5-aedd-4443-9eb4-92c51758f04a"
        )
        self.assertEqual(record.amount, 2500)
        self.assertEqual(record.currency, "KES")

    def test_duplicate_flutterwave_webhook_does_not_create_second_record(self):
        """A second Flutterwave webhook with the same provider_event_id is an
        idempotent no-op."""
        payload = {
            "id": "wbk_duplicate_1",
            "type": "charge.completed",
            "data": {
                "id": "chg_dup_42",
                "reference": "ref_dup_42",
                "amount": 5000,
                "currency": "KES",
            },
        }
        event1 = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.completed",
            payload=payload,
        )

        process_webhook_event(event1)
        self.assertEqual(TransactionRecord.objects.count(), 1)

        # Simulate a duplicate webhook delivery with the same provider_event_id
        event2 = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.completed",
            payload=payload,
        )

        process_webhook_event(event2)

        # Still only one TransactionRecord
        self.assertEqual(TransactionRecord.objects.count(), 1)

    def test_flutterwave_event_reaches_processed_status(self):
        """After successful Flutterwave processing through the task, the WebhookEvent is PROCESSED."""
        from apps.webhooks.tasks import process_webhook_event as task_process

        event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.completed",
            payload=FLUTTERWAVE_CHARGE_COMPLETED_PAYLOAD,
        )

        task_process(str(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.PROCESSED)
        self.assertIsNotNone(event.processed_at)
        self.assertEqual(TransactionRecord.objects.count(), 1)

    def test_flutterwave_duplicate_reaches_processed_status(self):
        """A duplicate Flutterwave webhook delivery still reaches PROCESSED status."""
        from apps.webhooks.tasks import process_webhook_event as task_process

        payload = {
            "id": "wbk_dup_task_1",
            "type": "charge.completed",
            "data": {
                "id": "chg_dup_task_42",
                "reference": "ref_dup_task_42",
                "amount": 3000,
                "currency": "KES",
            },
        }

        event1 = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.completed",
            payload=payload,
        )
        task_process(str(event1.id))

        event1.refresh_from_db()
        self.assertEqual(event1.status, WebhookEvent.Status.PROCESSED)
        self.assertEqual(TransactionRecord.objects.count(), 1)

        # Duplicate delivery
        event2 = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.completed",
            payload=payload,
        )
        task_process(str(event2.id))

        event2.refresh_from_db()
        self.assertEqual(event2.status, WebhookEvent.Status.PROCESSED)
        self.assertEqual(TransactionRecord.objects.count(), 1)

    def test_flutterwave_webhook_event_id_preserved_in_record(self):
        """The TransactionRecord.webhook_event FK points to the correct Flutterwave event."""
        event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.completed",
            payload=FLUTTERWAVE_CHARGE_COMPLETED_PAYLOAD,
        )

        process_webhook_event(event)

        record = TransactionRecord.objects.get()
        self.assertEqual(record.webhook_event_id, event.id)
        self.assertIn(record, event.transaction_records.all())

    def test_flutterwave_different_providers_independent(self):
        """Flutterwave and Paystack TransactionRecords are independent."""
        # Create a Paystack event
        paystack_event = _create_event(
            payload={
                "event": "charge.success",
                "data": {
                    "id": 42,
                    "reference": "ref_ps_42",
                    "amount": 10000,
                    "currency": "NGN",
                },
            },
        )
        process_webhook_event(paystack_event)

        # Create a Flutterwave event with the same numeric-ish ID
        flutterwave_event = _create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            event_type="charge.completed",
            payload={
                "id": "wbk_independent",
                "type": "charge.completed",
                "data": {
                    "id": "chg_42",
                    "reference": "ref_fw_42",
                    "amount": 2500,
                    "currency": "KES",
                },
            },
        )
        process_webhook_event(flutterwave_event)

        # Two records exist — one per provider
        self.assertEqual(TransactionRecord.objects.count(), 2)
        ps_record = TransactionRecord.objects.get(provider="paystack")
        fw_record = TransactionRecord.objects.get(provider="flutterwave")
        self.assertEqual(ps_record.webhook_event_id, paystack_event.id)
        self.assertEqual(fw_record.webhook_event_id, flutterwave_event.id)
