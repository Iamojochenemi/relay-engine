import uuid

from django.db import IntegrityError
from django.test import TestCase

from apps.webhooks.models import TransactionRecord, WebhookEvent


class WebhookEventModelTest(TestCase):
    """Tests for the WebhookEvent model."""

    def _create_event(self, **overrides):
        defaults = {
            "provider": WebhookEvent.Provider.PAYSTACK,
            "event_type": "charge.success",
            "idempotency_key": "test-key-001",
            "payload": {"event": "charge.success", "data": {}},
        }
        defaults.update(overrides)
        return WebhookEvent.objects.create(**defaults)

    # --- Creation ---

    def test_create_with_provider_event_id(self):
        event = self._create_event(provider_event_id="psk_evt_12345")
        self.assertEqual(event.provider_event_id, "psk_evt_12345")
        self.assertIsNotNone(event.id)

    def test_create_without_provider_event_id(self):
        event = self._create_event()
        self.assertIsNone(event.provider_event_id)

    # --- Defaults ---

    def test_default_status_is_received(self):
        event = self._create_event()
        self.assertEqual(event.status, WebhookEvent.Status.RECEIVED)

    # --- Constraints ---

    def test_provider_idempotency_key_unique_together(self):
        self._create_event(idempotency_key="dup-key")
        with self.assertRaises(IntegrityError):
            self._create_event(idempotency_key="dup-key")

    def test_same_idempotency_key_allowed_for_different_providers(self):
        self._create_event(
            provider=WebhookEvent.Provider.PAYSTACK,
            idempotency_key="shared-key",
        )
        event2 = self._create_event(
            provider=WebhookEvent.Provider.FLUTTERWAVE,
            idempotency_key="shared-key",
        )
        self.assertEqual(
            WebhookEvent.objects.filter(idempotency_key="shared-key").count(), 2
        )

    # --- Timestamps ---

    def test_received_at_auto_populated(self):
        event = self._create_event()
        self.assertIsNotNone(event.received_at)

    def test_processed_at_can_be_null(self):
        event = self._create_event()
        self.assertIsNone(event.processed_at)

    # --- Payload ---

    def test_payload_stores_json(self):
        data = {
            "event": "charge.success",
            "data": {"amount": 5000, "currency": "NGN"},
        }
        event = self._create_event(payload=data)
        event.refresh_from_db()
        self.assertEqual(event.payload, data)
        self.assertEqual(event.payload["data"]["amount"], 5000)

    # --- String representation ---

    def test_str_representation(self):
        event = self._create_event(
            provider=WebhookEvent.Provider.PAYSTACK,
            event_type="charge.success",
            status=WebhookEvent.Status.RECEIVED,
        )
        self.assertEqual(str(event), "[paystack] charge.success (received)")


class TransactionRecordModelTest(TestCase):
    """Tests for the TransactionRecord model."""

    def _create_webhook_event(self, **overrides):
        defaults = {
            "provider": WebhookEvent.Provider.PAYSTACK,
            "event_type": "charge.success",
            "idempotency_key": uuid.uuid4().hex,
            "payload": {"event": "charge.success", "data": {}},
        }
        defaults.update(overrides)
        return WebhookEvent.objects.create(**defaults)

    def _create_record(self, **overrides):
        webhook_event = overrides.pop("webhook_event", None) or self._create_webhook_event()
        defaults = {
            "webhook_event": webhook_event,
            "provider": WebhookEvent.Provider.PAYSTACK,
            "provider_event_id": "42",
            "reference": "ref_42",
            "amount": 10000,
            "currency": "NGN",
        }
        defaults.update(overrides)
        return TransactionRecord.objects.create(**defaults)

    # --- Creation ---

    def test_create_with_all_fields(self):
        record = self._create_record()
        self.assertIsNotNone(record.id)
        self.assertEqual(record.provider_event_id, "42")
        self.assertEqual(record.reference, "ref_42")
        self.assertEqual(record.amount, 10000)
        self.assertEqual(record.currency, "NGN")
        self.assertIsNotNone(record.created_at)

    def test_create_with_minimal_fields(self):
        record = self._create_record(
            provider_event_id="99",
            reference=None,
            amount=None,
            currency=None,
        )
        self.assertIsNone(record.reference)
        self.assertIsNone(record.amount)
        self.assertIsNone(record.currency)

    # --- Constraints ---

    def test_provider_event_id_unique_together(self):
        self._create_record(provider_event_id="dup-key")
        with self.assertRaises(IntegrityError):
            self._create_record(provider_event_id="dup-key")

    def test_same_provider_event_id_allowed_for_different_providers(self):
        we1 = self._create_webhook_event(provider=WebhookEvent.Provider.PAYSTACK)
        we2 = self._create_webhook_event(provider=WebhookEvent.Provider.FLUTTERWAVE)
        self._create_record(webhook_event=we1, provider="paystack", provider_event_id="shared")
        self._create_record(webhook_event=we2, provider="flutterwave", provider_event_id="shared")
        self.assertEqual(TransactionRecord.objects.filter(provider_event_id="shared").count(), 2)

    # --- FK ---

    def test_webhook_event_fk_cascade_protect(self):
        """Deleting a WebhookEvent with TransactionRecords is blocked by PROTECT."""
        record = self._create_record()
        with self.assertRaises(IntegrityError):
            record.webhook_event.delete()

    def test_reverse_relation(self):
        """TransactionRecords are accessible via webhook_event.transaction_records."""
        record = self._create_record()
        self.assertIn(record, record.webhook_event.transaction_records.all())

    # --- Ordering ---

    def test_default_ordering_by_created_at(self):
        """Records are ordered by -created_at."""
        record1 = self._create_record(provider_event_id="1")
        record2 = self._create_record(provider_event_id="2")
        records = list(TransactionRecord.objects.all())
        self.assertEqual(records[0].id, record2.id)
        self.assertEqual(records[1].id, record1.id)

    # --- String representation ---

    def test_str_representation(self):
        record = self._create_record(provider="paystack", provider_event_id="42")
        self.assertIn("paystack", str(record))
        self.assertIn("42", str(record))

    # --- UUID primary key ---

    def test_id_is_uuid(self):
        record = self._create_record()
        uuid.UUID(str(record.id))  # Should not raise
