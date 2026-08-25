from django.test import TestCase

from apps.webhooks.models import WebhookEvent
from apps.webhooks.services.normalization import (
    NormalizedWebhookEvent,
    normalize_flutterwave_event,
    normalize_paystack_event,
)


class NormalizedWebhookEventTest(TestCase):
    """Tests for the NormalizedWebhookEvent dataclass."""

    def test_fully_populated_instance(self):
        event = NormalizedWebhookEvent(
            provider="paystack",
            event_type="charge.success",
            provider_event_id="283498123",
            resource_type="transaction",
            reference="qzgbopkut8",
            amount=50000,
            currency="NGN",
            data={"raw_field": "value"},
        )

        self.assertEqual(event.provider, "paystack")
        self.assertEqual(event.event_type, "charge.success")
        self.assertEqual(event.provider_event_id, "283498123")
        self.assertEqual(event.resource_type, "transaction")
        self.assertEqual(event.reference, "qzgbopkut8")
        self.assertEqual(event.amount, 50000)
        self.assertEqual(event.currency, "NGN")
        self.assertEqual(event.data, {"raw_field": "value"})

    def test_optional_fields_default_to_none(self):
        event = NormalizedWebhookEvent(
            provider="flutterwave",
            event_type="charge.completed",
            resource_type="transfer",
            data={},
        )

        self.assertIsNone(event.provider_event_id)
        self.assertIsNone(event.reference)
        self.assertIsNone(event.amount)
        self.assertIsNone(event.currency)

    def test_data_field_stores_arbitrary_data(self):
        nested = {
            "customer": {"email": "[email protected]"},
            "metadata": [1, 2, 3],
            "flagged": False,
        }
        event = NormalizedWebhookEvent(
            provider="paystack",
            event_type="charge.success",
            resource_type="transaction",
            data=nested,
        )

        self.assertEqual(event.data["customer"]["email"], "[email protected]")
        self.assertEqual(event.data["metadata"], [1, 2, 3])
        self.assertFalse(event.data["flagged"])


# ---------------------------------------------------------------------------
# normalize_paystack_event
# ---------------------------------------------------------------------------


def _create_event(payload: dict) -> WebhookEvent:
    """Helper to create a persisted Paystack WebhookEvent."""
    return WebhookEvent.objects.create(
        provider=WebhookEvent.Provider.PAYSTACK,
        event_type=payload.get("event", "charge.success"),
        idempotency_key="test-key",
        payload=payload,
    )


class NormalizePaystackEventTest(TestCase):
    """Tests for the Paystack normalizer."""

    def test_charge_success_with_all_fields(self):
        payload = {
            "event": "charge.success",
            "data": {
                "id": 283498123,
                "status": "success",
                "reference": "qzgbopkut8",
                "amount": 50000,
                "currency": "NGN",
                "customer": {"email": "[email protected]"},
            },
        }
        event = _create_event(payload)
        result = normalize_paystack_event(event)

        self.assertEqual(result.provider, "paystack")
        self.assertEqual(result.event_type, "charge.success")
        self.assertEqual(result.resource_type, "transaction")
        self.assertEqual(result.provider_event_id, "283498123")
        self.assertEqual(result.reference, "qzgbopkut8")
        self.assertEqual(result.amount, 50000)
        self.assertEqual(result.currency, "NGN")
        self.assertEqual(result.data["customer"]["email"], "[email protected]")

    def test_missing_optional_fields(self):
        payload = {
            "event": "charge.success",
            "data": {},
        }
        event = _create_event(payload)
        result = normalize_paystack_event(event)

        self.assertEqual(result.provider, "paystack")
        self.assertEqual(result.event_type, "charge.success")
        self.assertIsNone(result.provider_event_id)
        self.assertIsNone(result.reference)
        self.assertIsNone(result.amount)
        self.assertIsNone(result.currency)
        self.assertEqual(result.data, {})

    def test_provider_event_id_converted_to_string(self):
        payload = {
            "event": "charge.success",
            "data": {
                "id": 12345,
                "reference": "ref_abc",
            },
        }
        event = _create_event(payload)
        result = normalize_paystack_event(event)

        self.assertIsInstance(result.provider_event_id, str)
        self.assertEqual(result.provider_event_id, "12345")

    def test_original_payload_data_preserved(self):
        payload = {
            "event": "charge.success",
            "data": {
                "id": 99,
                "reference": "ref_99",
                "amount": 1000,
                "currency": "NGN",
                "paid_at": "2026-01-15T10:30:00.000Z",
                "metadata": {"custom_fields": []},
            },
        }
        event = _create_event(payload)
        result = normalize_paystack_event(event)

        # All original data.* fields are present in the data dict
        self.assertEqual(result.data["paid_at"], "2026-01-15T10:30:00.000Z")
        self.assertEqual(result.data["metadata"]["custom_fields"], [])

    def test_original_event_id_is_webhook_event_id(self):
        """original_event_id is the UUID of the WebhookEvent, not the provider event."""
        payload = {
            "event": "charge.success",
            "data": {"id": 42, "reference": "ref_42"},
        }
        event = _create_event(payload)
        result = normalize_paystack_event(event)

        self.assertEqual(result.original_event_id, str(event.id))
        # It must NOT be the provider's event ID
        self.assertNotEqual(result.original_event_id, result.provider_event_id)

    def test_original_event_id_defaults_to_none(self):
        """NormalizedWebhookEvent.original_event_id defaults to None."""
        event = NormalizedWebhookEvent(
            provider="paystack",
            event_type="charge.success",
            resource_type="transaction",
            data={},
        )
        self.assertIsNone(event.original_event_id)


# ---------------------------------------------------------------------------
# normalize_flutterwave_event
# ---------------------------------------------------------------------------


def _create_flutterwave_event(payload: dict) -> WebhookEvent:
    """Helper to create a persisted Flutterwave WebhookEvent."""
    return WebhookEvent.objects.create(
        provider=WebhookEvent.Provider.FLUTTERWAVE,
        event_type=payload.get("type", "charge.completed"),
        idempotency_key="test-key-fw",
        payload=payload,
    )


FLUTTERWAVE_CHARGE_COMPLETED = {
    "id": "wbk_W5p6ktwU0jQ8RO4By860",
    "type": "charge.completed",
    "timestamp": 1735116884019,
    "data": {
        "id": "chg_Hq4oBRTJ4r",
        "status": "succeeded",
        "reference": "49c3c6f5-aedd-4443-9eb4-92c51758f04a",
        "amount": 2500,
        "currency": "KES",
        "customer": {
            "id": "cus_csm0pcQim4",
            "email": "[email protected]",
        },
    },
}


class NormalizeFlutterwaveEventTest(TestCase):
    """Tests for the Flutterwave normalizer."""

    def test_charge_completed_with_all_fields(self):
        event = _create_flutterwave_event(FLUTTERWAVE_CHARGE_COMPLETED)
        result = normalize_flutterwave_event(event)

        self.assertEqual(result.provider, "flutterwave")
        self.assertEqual(result.event_type, "charge.completed")
        self.assertEqual(result.resource_type, "transaction")
        self.assertEqual(result.provider_event_id, "chg_Hq4oBRTJ4r")
        self.assertEqual(
            result.reference, "49c3c6f5-aedd-4443-9eb4-92c51758f04a"
        )
        self.assertEqual(result.amount, 2500)
        self.assertEqual(result.currency, "KES")
        self.assertEqual(
            result.data["customer"]["email"], "[email protected]"
        )

    def test_original_event_id_is_webhook_event_id(self):
        """original_event_id is the UUID of the WebhookEvent, not the provider event."""
        event = _create_flutterwave_event(FLUTTERWAVE_CHARGE_COMPLETED)
        result = normalize_flutterwave_event(event)

        self.assertEqual(result.original_event_id, str(event.id))
        # It must NOT be the provider's charge ID
        self.assertNotEqual(result.original_event_id, result.provider_event_id)

    def test_webhook_level_id_not_used_as_provider_event_id(self):
        """The top-level 'id' in Flutterwave is the webhook delivery ID.

        It must NOT be confused with data.id which is the transaction ID.
        """
        event = _create_flutterwave_event(FLUTTERWAVE_CHARGE_COMPLETED)
        result = normalize_flutterwave_event(event)

        # provider_event_id should be the charge ID, not the webhook ID
        self.assertEqual(result.provider_event_id, "chg_Hq4oBRTJ4r")
        self.assertNotEqual(result.provider_event_id, "wbk_W5p6ktwU0jQ8RO4By860")

    def test_missing_optional_fields(self):
        payload = {
            "type": "charge.completed",
            "data": {},
        }
        event = _create_flutterwave_event(payload)
        result = normalize_flutterwave_event(event)

        self.assertEqual(result.provider, "flutterwave")
        self.assertEqual(result.event_type, "charge.completed")
        self.assertIsNone(result.provider_event_id)
        self.assertIsNone(result.reference)
        self.assertIsNone(result.amount)
        self.assertIsNone(result.currency)
        self.assertEqual(result.data, {})

    def test_provider_event_id_converted_to_string(self):
        payload = {
            "type": "charge.completed",
            "data": {
                "id": 12345,
                "reference": "ref_abc",
            },
        }
        event = _create_flutterwave_event(payload)
        result = normalize_flutterwave_event(event)

        self.assertIsInstance(result.provider_event_id, str)
        self.assertEqual(result.provider_event_id, "12345")

    def test_original_payload_data_preserved(self):
        payload = {
            "type": "charge.completed",
            "data": {
                "id": "chg_99",
                "reference": "ref_99",
                "amount": 1000,
                "currency": "NGN",
                "paid_at": "2026-01-15T10:30:00.000Z",
                "metadata": {"custom_fields": []},
            },
        }
        event = _create_flutterwave_event(payload)
        result = normalize_flutterwave_event(event)

        # All original data.* fields are present in the data dict
        self.assertEqual(result.data["paid_at"], "2026-01-15T10:30:00.000Z")
        self.assertEqual(result.data["metadata"]["custom_fields"], [])
