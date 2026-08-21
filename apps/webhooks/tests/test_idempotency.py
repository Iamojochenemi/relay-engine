import hashlib

from django.test import TestCase

from apps.webhooks.exceptions import IdempotencyKeyError
from apps.webhooks.models import WebhookEvent
from apps.webhooks.services.idempotency import (
    _extract_flutterwave,
    _extract_paystack,
    generate_idempotency_key,
)


# ---------------------------------------------------------------------------
# Realistic test fixtures (based on official provider documentation)
# ---------------------------------------------------------------------------

PAYSTACK_CHARGE_SUCCESS = {
    "event": "charge.success",
    "data": {
        "id": 283498123,
        "domain": "live",
        "status": "success",
        "reference": "qzgbopkut8",
        "amount": 50000,
        "gateway_response": "Approved by Financial Institution",
        "paid_at": "2024-01-15T12:00:00.000Z",
        "created_at": "2024-01-15T11:55:00.000Z",
        "channel": "card",
        "currency": "NGN",
        "ip_address": "102.89.23.45",
        "metadata": {"ref": "fpQk4Ddo7E"},
        "customer": {
            "id": 12345678,
            "customer_code": "CUSXXXXXXXXX",
            "email": "[email protected]",
        },
        "authorization": {
            "authorization_code": "AUTHXXXXXXXXX",
            "bin": "539999",
            "last4": "8888",
        },
    },
}

PAYSTACK_MINIMAL = {
    "event": "charge.success",
    "data": {
        "id": 999999999,
        "reference": "minimal_ref",
    },
}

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
        "description": None,
        "customer": {
            "id": "cus_csm0pcQim4",
            "email": "[email protected]",
        },
    },
}

FLUTTERWAVE_MINIMAL = {
    "id": "wbk_abc123",
    "type": "charge.completed",
    "data": {
        "id": "chg_Minimal123",
    },
}


# ---------------------------------------------------------------------------
# Paystack extractor tests
# ---------------------------------------------------------------------------


class PaystackExtractorTest(TestCase):
    """Unit tests for ``_extract_paystack``."""

    def test_extracts_data_id(self):
        result = _extract_paystack(PAYSTACK_CHARGE_SUCCESS)
        self.assertEqual(result, "283498123")

    def test_falls_back_to_reference_when_id_missing(self):
        payload = {"data": {"reference": "fallback_ref"}}
        result = _extract_paystack(payload)
        self.assertEqual(result, "ref:fallback_ref")

    def test_raises_when_no_identifier(self):
        payload = {"data": {"amount": 50000, "currency": "NGN"}}
        with self.assertRaises(IdempotencyKeyError):
            _extract_paystack(payload)

    def test_raises_when_data_missing(self):
        with self.assertRaises(IdempotencyKeyError):
            _extract_paystack({"event": "charge.success"})

    def test_raises_when_data_not_dict(self):
        with self.assertRaises(IdempotencyKeyError):
            _extract_paystack({"data": "unexpected"})


# ---------------------------------------------------------------------------
# Flutterwave extractor tests
# ---------------------------------------------------------------------------


class FlutterwaveExtractorTest(TestCase):
    """Unit tests for ``_extract_flutterwave``."""

    def test_extracts_data_id(self):
        result = _extract_flutterwave(FLUTTERWAVE_CHARGE_COMPLETED)
        self.assertEqual(result, "chg_Hq4oBRTJ4r")

    def test_falls_back_to_reference_when_id_missing(self):
        payload = {"data": {"reference": "fw-fallback-ref"}}
        result = _extract_flutterwave(payload)
        self.assertEqual(result, "ref:fw-fallback-ref")

    def test_raises_when_no_identifier(self):
        payload = {"data": {"amount": 2500, "currency": "KES"}}
        with self.assertRaises(IdempotencyKeyError):
            _extract_flutterwave(payload)

    def test_raises_when_data_missing(self):
        with self.assertRaises(IdempotencyKeyError):
            _extract_flutterwave({"id": "wbk_123", "type": "charge.completed"})

    def test_does_not_use_webhook_level_id(self):
        """The top-level 'id' is the webhook ID, not the transaction ID."""
        payload = {"id": "wbk_spurious", "data": {"amount": 1000}}
        with self.assertRaises(IdempotencyKeyError):
            _extract_flutterwave(payload)


# ---------------------------------------------------------------------------
# generate_idempotency_key tests
# ---------------------------------------------------------------------------


class GenerateIdempotencyKeyTest(TestCase):
    """Integration tests for the public ``generate_idempotency_key`` function."""

    # --- Determinism ---

    def test_same_paystack_webhook_produces_same_key(self):
        key1 = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            "charge.success",
            PAYSTACK_CHARGE_SUCCESS,
        )
        key2 = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            "charge.success",
            PAYSTACK_CHARGE_SUCCESS,
        )
        self.assertEqual(key1, key2)

    def test_same_flutterwave_webhook_produces_same_key(self):
        key1 = generate_idempotency_key(
            WebhookEvent.Provider.FLUTTERWAVE,
            "charge.completed",
            FLUTTERWAVE_CHARGE_COMPLETED,
        )
        key2 = generate_idempotency_key(
            WebhookEvent.Provider.FLUTTERWAVE,
            "charge.completed",
            FLUTTERWAVE_CHARGE_COMPLETED,
        )
        self.assertEqual(key1, key2)

    # --- Uniqueness across transactions ---

    def test_different_paystack_transactions_different_keys(self):
        key_a = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            "charge.success",
            PAYSTACK_CHARGE_SUCCESS,
        )
        key_b = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            "charge.success",
            PAYSTACK_MINIMAL,
        )
        self.assertNotEqual(key_a, key_b)

    def test_same_id_across_providers_different_keys(self):
        """Provider is part of the fingerprint, so same identifier ≠ same key."""
        payload_a = {"data": {"id": 12345}}
        payload_b = {"data": {"id": "12345"}}

        key_paystack = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            "charge.success",
            payload_a,
        )
        key_flutterwave = generate_idempotency_key(
            WebhookEvent.Provider.FLUTTERWAVE,
            "charge.completed",
            payload_b,
        )
        self.assertNotEqual(key_paystack, key_flutterwave)

    # --- Insensitivity to irrelevant fields ---

    def test_changing_irrelevant_payload_fields_does_not_change_key(self):
        base_key = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            "charge.success",
            PAYSTACK_CHARGE_SUCCESS,
        )
        modified = PAYSTACK_CHARGE_SUCCESS.copy()
        modified["data"] = {**modified["data"], "ip_address": "99.99.99.99"}
        modified["data"]["paid_at"] = "2099-12-31T23:59:59.000Z"

        modified_key = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            "charge.success",
            modified,
        )
        self.assertEqual(base_key, modified_key)

    def test_flutterwave_webhook_id_not_in_fingerprint(self):
        """The top-level 'id' in Flutterwave is the webhook delivery ID."""
        payload_v1 = {
            "id": "wbk_v1",
            "type": "charge.completed",
            "data": {"id": "chg_fixed"},
        }
        payload_v2 = {
            "id": "wbk_v2",
            "type": "charge.completed",
            "data": {"id": "chg_fixed"},
        }
        key1 = generate_idempotency_key(
            WebhookEvent.Provider.FLUTTERWAVE,
            "charge.completed",
            payload_v1,
        )
        key2 = generate_idempotency_key(
            WebhookEvent.Provider.FLUTTERWAVE,
            "charge.completed",
            payload_v2,
        )
        self.assertEqual(key1, key2)

    # --- Event type included in fingerprint ---

    def test_different_event_types_different_keys(self):
        """Same transaction, different event type → different key."""
        payload = {"data": {"id": "chg_123"}}

        key_success = generate_idempotency_key(
            WebhookEvent.Provider.FLUTTERWAVE,
            "charge.completed",
            payload,
        )
        key_failed = generate_idempotency_key(
            WebhookEvent.Provider.FLUTTERWAVE,
            "charge.failed",
            payload,
        )
        self.assertNotEqual(key_success, key_failed)

    # --- SHA-256 fingerprint construction ---

    def test_key_is_sha256_hex_digest(self):
        key = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            "charge.success",
            PAYSTACK_MINIMAL,
        )
        # SHA-256 hex digest is exactly 64 lowercase hex characters
        self.assertEqual(len(key), 64)
        self.assertTrue(all(c in "0123456789abcdef" for c in key))

    def test_canonical_string_construction(self):
        """Verify the exact canonical string used for hashing."""
        key = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            "charge.success",
            PAYSTACK_MINIMAL,
        )
        expected_canonical = "paystack|charge.success|999999999"
        expected_key = hashlib.sha256(expected_canonical.encode("utf-8")).hexdigest()
        self.assertEqual(key, expected_key)

    # --- Error handling ---

    def test_unknown_provider_raises_error(self):
        with self.assertRaises(IdempotencyKeyError):
            generate_idempotency_key("unknown_provider", "event", {"data": {}})

    def test_missing_identifier_raises_error(self):
        with self.assertRaises(IdempotencyKeyError):
            generate_idempotency_key(
                WebhookEvent.Provider.PAYSTACK,
                "charge.success",
                {"data": {"amount": 50000}},
            )

    # --- Cross-provider isolation ---

    def test_paystack_and_flutterwave_minimal_same_numeric_id(self):
        """Even with trivially similar payloads, provider isolation holds."""
        paystack_payload = {"data": {"id": 42}}
        flutterwave_payload = {"data": {"id": "42"}}

        key_ps = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            "charge.success",
            paystack_payload,
        )
        key_fw = generate_idempotency_key(
            WebhookEvent.Provider.FLUTTERWAVE,
            "charge.completed",
            flutterwave_payload,
        )
        self.assertNotEqual(key_ps, key_fw)
