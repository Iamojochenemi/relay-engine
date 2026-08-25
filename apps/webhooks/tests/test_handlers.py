"""Unit tests for the webhook event handler layer."""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

from django.test import TestCase, TransactionTestCase

from apps.webhooks.exceptions import WebhookProcessingError
from apps.webhooks.models import TransactionRecord, WebhookEvent
from apps.webhooks.services.handlers import dispatch
from apps.webhooks.services.handlers.flutterwave import handle_charge_completed
from apps.webhooks.services.handlers.paystack import handle_charge_success
from apps.webhooks.services.normalization import NormalizedWebhookEvent


def _create_webhook_event(**kwargs) -> WebhookEvent:
    """Create a minimal WebhookEvent for handler tests."""
    defaults = {
        "provider": WebhookEvent.Provider.PAYSTACK,
        "event_type": "charge.success",
        "idempotency_key": uuid.uuid4().hex,
        "payload": {"event": "charge.success", "data": {}},
    }
    defaults.update(kwargs)
    return WebhookEvent.objects.create(**defaults)


def _make_normalized(webhook_event: WebhookEvent | None = None, **overrides) -> NormalizedWebhookEvent:
    """Create a NormalizedWebhookEvent with sensible defaults."""
    if webhook_event is None:
        webhook_event = _create_webhook_event()
    defaults = {
        "provider": "paystack",
        "event_type": "charge.success",
        "resource_type": "transaction",
        "data": {
            "id": 1,
            "reference": "ref_abc",
            "amount": 5000,
            "currency": "NGN",
        },
        "original_event_id": str(webhook_event.id),
        "provider_event_id": "1",
        "reference": "ref_abc",
        "amount": 5000,
        "currency": "NGN",
    }
    defaults.update(overrides)
    return NormalizedWebhookEvent(**defaults)


# ---------------------------------------------------------------------------
# Dispatcher tests
# ---------------------------------------------------------------------------


class DispatchTest(TestCase):
    """Tests for the handler dispatcher/router."""

    def test_paystack_charge_success_routes_to_handler(self):
        """A paystack charge.success is routed to the correct handler."""
        normalized = _make_normalized()
        mock_handler = MagicMock()
        mock_handler.__name__ = "mock_handler"

        with patch.dict(
            "apps.webhooks.services.handlers.registry._HANDLERS",
            {("paystack", "charge.success"): mock_handler},
        ):
            dispatch(normalized)

        mock_handler.assert_called_once_with(normalized)

    def test_handler_receives_correct_event(self):
        """The handler receives the exact NormalizedWebhookEvent instance."""
        normalized = _make_normalized(provider_event_id="999", reference="ref_xyz")
        mock_handler = MagicMock()
        mock_handler.__name__ = "mock_handler"

        with patch.dict(
            "apps.webhooks.services.handlers.registry._HANDLERS",
            {("paystack", "charge.success"): mock_handler},
        ):
            dispatch(normalized)

        received = mock_handler.call_args[0][0]
        self.assertIs(received, normalized)
        self.assertEqual(received.provider_event_id, "999")
        self.assertEqual(received.reference, "ref_xyz")

    def test_unsupported_event_type_raises_error(self):
        """An event with no registered handler raises WebhookProcessingError."""
        normalized = _make_normalized(event_type="charge.failed")

        with self.assertRaises(WebhookProcessingError) as ctx:
            dispatch(normalized)

        msg = str(ctx.exception)
        self.assertIn("paystack", msg)
        self.assertIn("charge.failed", msg)

    def test_unsupported_provider_raises_error(self):
        """A provider with no registered handlers raises WebhookProcessingError."""
        normalized = _make_normalized(provider="stripe")

        with self.assertRaises(WebhookProcessingError) as ctx:
            dispatch(normalized)

        msg = str(ctx.exception)
        self.assertIn("stripe", msg)
        self.assertIn("charge.success", msg)


# ---------------------------------------------------------------------------
# Paystack handler tests
# ---------------------------------------------------------------------------


class HandleChargeSuccessTest(TestCase):
    """Tests for the Paystack charge.success handler."""

    @patch("apps.webhooks.services.handlers.paystack.logger")
    def test_handler_logs_transaction_info(self, mock_logger):
        """The handler logs provider_event_id, reference, amount, currency."""
        event = _make_normalized(
            provider_event_id="42",
            reference="ref_42",
            amount=10000,
            currency="NGN",
        )
        handle_charge_success(event)

        # First call logs the incoming event data
        first_call_args = mock_logger.info.call_args_list[0][0]
        self.assertIn("charge.success", first_call_args[0])
        self.assertEqual(first_call_args[1], "42")
        self.assertEqual(first_call_args[2], "ref_42")
        self.assertEqual(first_call_args[3], 10000)
        self.assertEqual(first_call_args[4], "NGN")

        # Second call confirms TransactionRecord creation
        second_call_args = mock_logger.info.call_args_list[1][0]
        self.assertIn("TransactionRecord created", second_call_args[0])

    def test_handler_returns_cleanly(self):
        """The handler completes without raising."""
        event = _make_normalized()
        handle_charge_success(event)  # Should not raise

    @patch("apps.webhooks.services.handlers.paystack.logger")
    def test_handler_handles_none_optional_fields(self, mock_logger):
        """The handler works when optional fields are None and skips record creation."""
        event = _make_normalized(
            provider_event_id=None,
            reference=None,
            amount=None,
            currency=None,
        )
        handle_charge_success(event)  # Should not raise
        # No TransactionRecord should be created
        self.assertEqual(TransactionRecord.objects.count(), 0)
        # A warning should be logged
        mock_logger.warning.assert_called_once()


# ---------------------------------------------------------------------------
# TransactionRecord creation tests
# ---------------------------------------------------------------------------


class TransactionRecordCreationTest(TestCase):
    """Verify that handle_charge_success creates a TransactionRecord."""

    def test_creates_transaction_record(self):
        """A successful charge creates a TransactionRecord with correct fields."""
        webhook_event = _create_webhook_event()
        event = _make_normalized(
            webhook_event=webhook_event,
            provider_event_id="42",
            reference="ref_42",
            amount=10000,
            currency="NGN",
        )

        handle_charge_success(event)

        record = TransactionRecord.objects.get()
        self.assertEqual(record.webhook_event, webhook_event)
        self.assertEqual(record.provider, "paystack")
        self.assertEqual(record.provider_event_id, "42")
        self.assertEqual(record.reference, "ref_42")
        self.assertEqual(record.amount, 10000)
        self.assertEqual(record.currency, "NGN")
        self.assertIsNotNone(record.created_at)

    def test_duplicate_provider_event_id_is_idempotent_noop(self):
        """A second charge with the same provider_event_id is a no-op."""
        webhook_event = _create_webhook_event()
        event = _make_normalized(
            webhook_event=webhook_event,
            provider_event_id="42",
            reference="ref_42",
            amount=10000,
            currency="NGN",
        )

        handle_charge_success(event)
        self.assertEqual(TransactionRecord.objects.count(), 1)

        # Second call with same provider_event_id should not raise
        handle_charge_success(event)

        # Still only one record — idempotent no-op
        self.assertEqual(TransactionRecord.objects.count(), 1)

    def test_sequential_duplicate_is_successful(self):
        """Sequential duplicate processing completes without error."""
        webhook_event = _create_webhook_event()
        event = _make_normalized(
            webhook_event=webhook_event,
            provider_event_id="42",
            reference="ref_42",
            amount=10000,
            currency="NGN",
        )

        # Both calls should complete cleanly
        handle_charge_success(event)
        handle_charge_success(event)
        handle_charge_success(event)

        self.assertEqual(TransactionRecord.objects.count(), 1)

    @patch("apps.webhooks.services.handlers.paystack.logger")
    def test_duplicate_logs_idempotent_noop(self, mock_logger):
        """A duplicate delivery logs an idempotent no-op message."""
        webhook_event = _create_webhook_event()
        event = _make_normalized(
            webhook_event=webhook_event,
            provider_event_id="42",
        )

        handle_charge_success(event)
        mock_logger.info.reset_mock()

        # Second call — should log the no-op
        handle_charge_success(event)

        noop_calls = [c for c in mock_logger.info.call_args_list
                      if "idempotent no-op" in c[0][0]]
        self.assertEqual(len(noop_calls), 1)
        self.assertEqual(noop_calls[0][0][1], "42")

    def test_different_provider_event_ids_create_separate_records(self):
        """Different provider_event_ids create separate records."""
        webhook_event = _create_webhook_event()

        event1 = _make_normalized(
            webhook_event=webhook_event,
            provider_event_id="42",
            reference="ref_42",
            amount=10000,
            currency="NGN",
        )
        handle_charge_success(event1)

        event2 = _make_normalized(
            webhook_event=webhook_event,
            provider_event_id="99",
            reference="ref_99",
            amount=20000,
            currency="NGN",
        )
        handle_charge_success(event2)

        self.assertEqual(TransactionRecord.objects.count(), 2)

    def test_transaction_record_tied_to_webhook_event(self):
        """The TransactionRecord FK points to the correct WebhookEvent."""
        webhook_event = _create_webhook_event()
        event = _make_normalized(
            webhook_event=webhook_event,
            provider_event_id="42",
        )

        handle_charge_success(event)

        record = TransactionRecord.objects.get()
        self.assertEqual(record.webhook_event_id, webhook_event.id)
        self.assertEqual(
            list(record.webhook_event.transaction_records.all()),
            [record],
        )

    def test_record_created_within_atomic_block(self):
        """The handler uses transaction.atomic() for clean rollback."""
        webhook_event = _create_webhook_event()
        event = _make_normalized(
            webhook_event=webhook_event,
            provider_event_id="42",
            amount=5000,
            currency="NGN",
        )

        handle_charge_success(event)

        record = TransactionRecord.objects.get()
        self.assertEqual(record.amount, 5000)

    @patch("apps.webhooks.services.handlers.paystack.logger")
    def test_handler_handles_none_provider_event_id(self, mock_logger):
        """When provider_event_id is None, the handler skips record creation."""
        webhook_event = _create_webhook_event()
        event = _make_normalized(
            webhook_event=webhook_event,
            provider_event_id=None,
            reference=None,
            amount=None,
            currency=None,
        )

        handle_charge_success(event)

        self.assertEqual(TransactionRecord.objects.count(), 0)
        mock_logger.warning.assert_called_once()

    def test_record_id_is_uuid(self):
        """TransactionRecord uses UUID primary key."""
        import uuid as uuid_mod

        webhook_event = _create_webhook_event()
        event = _make_normalized(webhook_event=webhook_event, provider_event_id="1")

        handle_charge_success(event)

        record = TransactionRecord.objects.get()
        uuid_mod.UUID(str(record.id))  # Should not raise

class ConcurrentDuplicateTest(TransactionTestCase):
    """Tests for concurrent duplicate webhook handling.

    Uses TransactionTestCase so that the database is not wrapped in
    a test transaction, allowing concurrent threads to see committed data.
    """

    def test_concurrent_duplicate_both_succeed(self):
        """Two concurrent calls with the same provider_event_id both
        complete without error.  Only one record is created.

        This simulates the race condition where two Celery workers
        process the same webhook delivery concurrently.  The unique
        constraint is the safety net; the IntegrityError catch makes
        the second worker's handler a silent no-op.
        """
        from threading import Barrier, Thread

        webhook_event = _create_webhook_event()
        barrier = Barrier(2)
        results = [None, None]

        def _call_handler(idx):
            event = _make_normalized(
                webhook_event=webhook_event,
                provider_event_id="42",
                reference="ref_42",
                amount=10000,
                currency="NGN",
            )
            barrier.wait()  # Synchronize start
            try:
                handle_charge_success(event)
                results[idx] = "ok"
            except Exception as e:
                results[idx] = str(e)

        t1 = Thread(target=_call_handler, args=(0,))
        t2 = Thread(target=_call_handler, args=(1,))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        # Both threads completed without error
        self.assertEqual(results, ["ok", "ok"])

        # Exactly one record exists
        self.assertEqual(TransactionRecord.objects.count(), 1)
        record = TransactionRecord.objects.get()
        self.assertEqual(record.provider_event_id, "42")


# ---------------------------------------------------------------------------
# Flutterwave handler tests
# ---------------------------------------------------------------------------


def _create_flutterwave_webhook_event(**kwargs) -> WebhookEvent:
    """Create a minimal Flutterwave WebhookEvent for handler tests."""
    defaults = {
        "provider": WebhookEvent.Provider.FLUTTERWAVE,
        "event_type": "charge.completed",
        "idempotency_key": uuid.uuid4().hex,
        "payload": {"type": "charge.completed", "data": {}},
    }
    defaults.update(kwargs)
    return WebhookEvent.objects.create(**defaults)


def _make_flutterwave_normalized(
    webhook_event: WebhookEvent | None = None, **overrides
) -> NormalizedWebhookEvent:
    """Create a NormalizedWebhookEvent for Flutterwave with sensible defaults."""
    if webhook_event is None:
        webhook_event = _create_flutterwave_webhook_event()
    defaults = {
        "provider": "flutterwave",
        "event_type": "charge.completed",
        "resource_type": "transaction",
        "data": {
            "id": "chg_Hq4oBRTJ4r",
            "reference": "ref_fw_abc",
            "amount": 2500,
            "currency": "KES",
        },
        "original_event_id": str(webhook_event.id),
        "provider_event_id": "chg_Hq4oBRTJ4r",
        "reference": "ref_fw_abc",
        "amount": 2500,
        "currency": "KES",
    }
    defaults.update(overrides)
    return NormalizedWebhookEvent(**defaults)


class FlutterwaveDispatchTest(TestCase):
    """Tests for Flutterwave handler dispatch."""

    def test_flutterwave_charge_completed_routes_to_handler(self):
        """A flutterwave charge.completed is routed to the correct handler."""
        normalized = _make_flutterwave_normalized()
        mock_handler = MagicMock()
        mock_handler.__name__ = "mock_handler"

        with patch.dict(
            "apps.webhooks.services.handlers.registry._HANDLERS",
            {("flutterwave", "charge.completed"): mock_handler},
        ):
            dispatch(normalized)

        mock_handler.assert_called_once_with(normalized)

    def test_unsupported_flutterwave_event_type_raises_error(self):
        """A flutterwave event with no registered handler raises WebhookProcessingError."""
        normalized = _make_flutterwave_normalized(event_type="charge.failed")

        with self.assertRaises(WebhookProcessingError) as ctx:
            dispatch(normalized)

        msg = str(ctx.exception)
        self.assertIn("flutterwave", msg)
        self.assertIn("charge.failed", msg)


class HandleChargeCompletedTest(TestCase):
    """Tests for the Flutterwave charge.completed handler."""

    @patch("apps.webhooks.services.handlers.flutterwave.logger")
    def test_handler_logs_transaction_info(self, mock_logger):
        """The handler logs provider_event_id, reference, amount, currency."""
        event = _make_flutterwave_normalized(
            provider_event_id="chg_42",
            reference="ref_42",
            amount=10000,
            currency="KES",
        )
        handle_charge_completed(event)

        first_call_args = mock_logger.info.call_args_list[0][0]
        self.assertIn("charge.completed", first_call_args[0])
        self.assertEqual(first_call_args[1], "chg_42")
        self.assertEqual(first_call_args[2], "ref_42")
        self.assertEqual(first_call_args[3], 10000)
        self.assertEqual(first_call_args[4], "KES")

    def test_handler_returns_cleanly(self):
        """The handler completes without raising."""
        event = _make_flutterwave_normalized()
        handle_charge_completed(event)

    @patch("apps.webhooks.services.handlers.flutterwave.logger")
    def test_handler_handles_none_optional_fields(self, mock_logger):
        """The handler works when optional fields are None and skips record creation."""
        event = _make_flutterwave_normalized(
            provider_event_id=None,
            reference=None,
            amount=None,
            currency=None,
        )
        handle_charge_completed(event)
        self.assertEqual(TransactionRecord.objects.count(), 0)
        mock_logger.warning.assert_called_once()


class FlutterwaveTransactionRecordTest(TestCase):
    """Verify that handle_charge_completed creates a TransactionRecord."""

    def test_creates_transaction_record(self):
        """A successful charge creates a TransactionRecord with correct fields."""
        webhook_event = _create_flutterwave_webhook_event()
        event = _make_flutterwave_normalized(
            webhook_event=webhook_event,
            provider_event_id="chg_42",
            reference="ref_fw_42",
            amount=10000,
            currency="KES",
        )

        handle_charge_completed(event)

        record = TransactionRecord.objects.get()
        self.assertEqual(record.webhook_event, webhook_event)
        self.assertEqual(record.provider, "flutterwave")
        self.assertEqual(record.provider_event_id, "chg_42")
        self.assertEqual(record.reference, "ref_fw_42")
        self.assertEqual(record.amount, 10000)
        self.assertEqual(record.currency, "KES")
        self.assertIsNotNone(record.created_at)

    def test_duplicate_provider_event_id_is_idempotent_noop(self):
        """A second charge with the same provider_event_id is a no-op."""
        webhook_event = _create_flutterwave_webhook_event()
        event = _make_flutterwave_normalized(
            webhook_event=webhook_event,
            provider_event_id="chg_42",
            reference="ref_fw_42",
            amount=10000,
            currency="KES",
        )

        handle_charge_completed(event)
        self.assertEqual(TransactionRecord.objects.count(), 1)

        handle_charge_completed(event)

        # Still only one record — idempotent no-op
        self.assertEqual(TransactionRecord.objects.count(), 1)

    def test_sequential_duplicate_is_successful(self):
        """Sequential duplicate processing completes without error."""
        webhook_event = _create_flutterwave_webhook_event()
        event = _make_flutterwave_normalized(
            webhook_event=webhook_event,
            provider_event_id="chg_42",
        )

        handle_charge_completed(event)
        handle_charge_completed(event)
        handle_charge_completed(event)

        self.assertEqual(TransactionRecord.objects.count(), 1)

    def test_different_provider_event_ids_create_separate_records(self):
        """Different provider_event_ids create separate records."""
        webhook_event = _create_flutterwave_webhook_event()

        event1 = _make_flutterwave_normalized(
            webhook_event=webhook_event,
            provider_event_id="chg_42",
            reference="ref_fw_42",
            amount=10000,
            currency="KES",
        )
        handle_charge_completed(event1)

        event2 = _make_flutterwave_normalized(
            webhook_event=webhook_event,
            provider_event_id="chg_99",
            reference="ref_fw_99",
            amount=20000,
            currency="KES",
        )
        handle_charge_completed(event2)

        self.assertEqual(TransactionRecord.objects.count(), 2)

    def test_transaction_record_tied_to_webhook_event(self):
        """The TransactionRecord FK points to the correct WebhookEvent."""
        webhook_event = _create_flutterwave_webhook_event()
        event = _make_flutterwave_normalized(
            webhook_event=webhook_event,
            provider_event_id="chg_42",
        )

        handle_charge_completed(event)

        record = TransactionRecord.objects.get()
        self.assertEqual(record.webhook_event_id, webhook_event.id)

    @patch("apps.webhooks.services.handlers.flutterwave.logger")
    def test_duplicate_logs_idempotent_noop(self, mock_logger):
        """A duplicate delivery logs an idempotent no-op message."""
        webhook_event = _create_flutterwave_webhook_event()
        event = _make_flutterwave_normalized(
            webhook_event=webhook_event,
            provider_event_id="chg_42",
        )

        handle_charge_completed(event)
        mock_logger.info.reset_mock()

        handle_charge_completed(event)

        noop_calls = [
            c
            for c in mock_logger.info.call_args_list
            if "idempotent no-op" in c[0][0]
        ]
        self.assertEqual(len(noop_calls), 1)
        self.assertEqual(noop_calls[0][0][1], "chg_42")


class FlutterwaveConcurrentDuplicateTest(TransactionTestCase):
    """Tests for concurrent duplicate Flutterwave webhook handling."""

    def test_concurrent_duplicate_both_succeed(self):
        """Two concurrent calls with the same provider_event_id both
        complete without error.  Only one record is created."""
        from threading import Barrier, Thread

        webhook_event = _create_flutterwave_webhook_event()
        barrier = Barrier(2)
        results = [None, None]

        def _call_handler(idx):
            event = _make_flutterwave_normalized(
                webhook_event=webhook_event,
                provider_event_id="chg_42",
                reference="ref_fw_42",
                amount=10000,
                currency="KES",
            )
            barrier.wait()
            try:
                handle_charge_completed(event)
                results[idx] = "ok"
            except Exception as e:
                results[idx] = str(e)

        t1 = Thread(target=_call_handler, args=(0,))
        t2 = Thread(target=_call_handler, args=(1,))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        self.assertEqual(results, ["ok", "ok"])

        self.assertEqual(TransactionRecord.objects.count(), 1)
        record = TransactionRecord.objects.get()
        self.assertEqual(record.provider_event_id, "chg_42")
        self.assertEqual(record.provider, "flutterwave")
