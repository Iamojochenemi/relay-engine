from django.db import IntegrityError
from django.test import TestCase

from apps.webhooks.models import WebhookEvent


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
