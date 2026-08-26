"""
Endpoint tests for webhook ingestion.

Tests the full receive → verify → store → ack flow for both providers.
Covers happy paths, security, error handling, duplicates, and race conditions.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from unittest.mock import patch

import django.core.cache

from django.contrib.auth.models import User
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from apps.webhooks.models import WebhookEvent
from apps.webhooks.services.idempotency import generate_idempotency_key


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

PAYSTACK_SECRET = "sk_test_abc123secretkey"
FLUTTERWAVE_SECRET = "FLWSECK-abc123secret-hash"

# Realistic Paystack payload
PAYSTACK_PAYLOAD = {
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

# Realistic Flutterwave payload
FLUTTERWAVE_PAYLOAD = {
    "id": "wbk_W5p6ktwU0jQ8RO4By860",
    "type": "charge.completed",
    "timestamp": 1735116884019,
    "data": {
        "id": "chg_Hq4oBRTJ4r",
        "status": "succeeded",
        "reference": "49c3c6f5-aedd-4443-9eb4-92c1758f04a",
        "amount": 2500,
        "currency": "KES",
        "customer": {"email": "[email protected]"},
    },
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _compute_paystack_signature(secret: str, body: bytes) -> str:
    """Compute Paystack HMAC SHA-512 hex signature."""
    return hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha512,
    ).hexdigest()


def _compute_flutterwave_signature(secret: str, body: bytes) -> str:
    """Compute Flutterwave HMAC SHA-256 base64 signature."""
    digest = hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode("utf-8")


def _paystack_body(payload: dict | None = None) -> bytes:
    """Encode a Paystack payload as JSON bytes."""
    return json.dumps(payload or PAYSTACK_PAYLOAD, separators=(",", ":")).encode(
        "utf-8"
    )


def _flutterwave_body(payload: dict | None = None) -> bytes:
    """Encode a Flutterwave payload as JSON bytes."""
    return json.dumps(
        payload or FLUTTERWAVE_PAYLOAD, separators=(",", ":")
    ).encode("utf-8")


# ===========================================================================
# Paystack endpoint tests
# ===========================================================================


class PaystackWebhookEndpointTest(TestCase):
    """Tests for POST /api/v1/webhooks/paystack/"""

    def setUp(self):
        self.client = APIClient()
        self.url = "/api/v1/webhooks/paystack/"
        self.patcher = patch.dict(
            os.environ, {"PAYSTACK_SECRET_KEY": PAYSTACK_SECRET}
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    # --- Happy path ---

    @patch("apps.webhooks.views.process_webhook_event")
    def test_valid_signed_webhook_creates_event(self, mock_task):
        """A correctly signed Paystack webhook creates a WebhookEvent."""
        body = _paystack_body()
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)

        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.data["status"], "accepted")
        self.assertIn("event_id", response.data)

        event = WebhookEvent.objects.get()
        self.assertEqual(response.data["event_id"], str(event.id))
        expected_key = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            "charge.success",
            PAYSTACK_PAYLOAD,
        )
        self.assertEqual(event.provider, WebhookEvent.Provider.PAYSTACK)
        self.assertEqual(event.event_type, "charge.success")
        self.assertEqual(event.idempotency_key, expected_key)
        self.assertEqual(event.payload["data"]["id"], 283498123)
        self.assertEqual(event.status, WebhookEvent.Status.RECEIVED)
        # Task will be dispatched via on_commit (verified in TransactionTestCase)

    def test_valid_event_has_correct_fields(self):
        """Created event populates all expected fields."""
        body = _paystack_body()
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)

        self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )

        event = WebhookEvent.objects.get()
        self.assertIsNotNone(event.id)  # UUID primary key
        self.assertIsNotNone(event.received_at)
        self.assertIsNone(event.processed_at)
        self.assertIsNone(event.error_message)

    # --- Invalid signature ---

    def test_invalid_signature_rejected(self):
        """A webhook with an incorrect signature is rejected."""
        body = _paystack_body()

        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE="a" * 128,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["detail"], "Invalid signature.")
        self.assertFalse(WebhookEvent.objects.exists())

    def test_missing_signature_rejected(self):
        """A webhook without a signature header is rejected."""
        body = _paystack_body()

        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(WebhookEvent.objects.exists())

    def test_empty_signature_rejected(self):
        """An empty signature header is rejected."""
        body = _paystack_body()

        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE="",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(WebhookEvent.objects.exists())

    # --- Duplicate handling ---

    @patch("apps.webhooks.views.process_webhook_event")
    def test_duplicate_webhook_returns_duplicate(self, mock_task):
        """Sending the same signed webhook twice returns duplicate."""
        body = _paystack_body()
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)

        # First request — accepted
        response1 = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )
        self.assertEqual(response1.status_code, status.HTTP_202_ACCEPTED)

        # Second request — duplicate
        response2 = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )
        self.assertEqual(response2.status_code, status.HTTP_200_OK)
        self.assertEqual(response2.data["status"], "duplicate")

        # Only one event in the database
        self.assertEqual(WebhookEvent.objects.count(), 1)

    @patch("apps.webhooks.views.process_webhook_event")
    def test_duplicate_does_not_create_second_record(self, mock_task):
        """Duplicate webhook leaves exactly one WebhookEvent."""
        body = _paystack_body()
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)

        for _ in range(5):
            self.client.post(
                self.url,
                data=body,
                content_type="application/json",
                HTTP_X_PAYSTACK_SIGNATURE=sig,
            )

        self.assertEqual(WebhookEvent.objects.count(), 1)

    # --- Malformed JSON ---

    def test_malformed_json_after_valid_signature_rejected(self):
        """If signature is valid but JSON is malformed, reject safely."""
        # Sign some invalid JSON with a valid signature
        malformed_body = b"{invalid json"
        sig = _compute_paystack_signature(PAYSTACK_SECRET, malformed_body)

        response = self.client.post(
            self.url,
            data=malformed_body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Malformed JSON", response.data["detail"])
        self.assertFalse(WebhookEvent.objects.exists())

    # --- Missing configuration ---

    def test_missing_configuration_returns_500(self):
        """Missing PAYSTACK_SECRET_KEY returns a safe 500 error."""
        self.patcher.stop()
        with patch.dict(os.environ, {"PAYSTACK_SECRET_KEY": ""}, clear=False):
            response = self.client.post(
                self.url,
                data=_paystack_body(),
                content_type="application/json",
            )

        self.assertEqual(
            response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR
        )
        self.assertIn("configuration", response.data["detail"].lower())
        # Ensure no secrets leak in the response
        self.assertNotIn(PAYSTACK_SECRET, json.dumps(response.data))

    # --- HTTP method restrictions ---

    def test_get_rejected(self):
        """GET requests are rejected."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_put_rejected(self):
        """PUT requests are rejected."""
        response = self.client.put(self.url, data=b"{}", content_type="application/json")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_patch_rejected(self):
        """PATCH requests are rejected."""
        response = self.client.patch(
            self.url, data=b"{}", content_type="application/json"
        )
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_delete_rejected(self):
        """DELETE requests are rejected."""
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    # --- Signature verification ordering ---

    def test_invalid_signature_never_reaches_database(self):
        """Invalid webhooks never cause a database write."""
        body = _paystack_body()

        self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE="wrong",
        )

        self.assertEqual(WebhookEvent.objects.count(), 0)

    def test_modified_payload_rejected(self):
        """A valid signature for a modified payload is rejected."""
        body = _paystack_body()
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)

        # Modify the body after signing
        modified_body = body.replace(b"50000", b"99999")

        response = self.client.post(
            self.url,
            data=modified_body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(WebhookEvent.objects.exists())

    # --- Response consistency ---

    @patch("apps.webhooks.views.process_webhook_event")
    def test_accepted_response_format(self, mock_task):
        """Accepted response has consistent format."""
        body = _paystack_body()
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)

        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )

        self.assertEqual(response.data["status"], "accepted")
        self.assertIn("event_id", response.data)
        # Verify event_id is a valid UUID string
        import uuid
        uuid.UUID(response.data["event_id"])

    def test_duplicate_response_format(self):
        """Duplicate response has consistent format."""
        body = _paystack_body()
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)

        # Create the first event
        self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )

        # Send duplicate
        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )

        self.assertEqual(response.data, {"status": "duplicate"})


# ===========================================================================
# Flutterwave endpoint tests
# ===========================================================================


class FlutterwaveWebhookEndpointTest(TestCase):
    """Tests for POST /api/v1/webhooks/flutterwave/"""

    def setUp(self):
        self.client = APIClient()
        self.url = "/api/v1/webhooks/flutterwave/"
        self.patcher = patch.dict(
            os.environ, {"FLUTTERWAVE_SECRET_HASH": FLUTTERWAVE_SECRET}
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    # --- Happy path ---

    @patch("apps.webhooks.views.process_webhook_event")
    def test_valid_signed_webhook_creates_event(self, mock_task):
        """A correctly signed Flutterwave webhook creates a WebhookEvent."""
        body = _flutterwave_body()
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, body)

        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.data["status"], "accepted")
        self.assertIn("event_id", response.data)

        event = WebhookEvent.objects.get()
        self.assertEqual(response.data["event_id"], str(event.id))
        self.assertEqual(event.provider, WebhookEvent.Provider.FLUTTERWAVE)
        self.assertEqual(event.event_type, "charge.completed")
        self.assertEqual(
            event.payload["data"]["id"], "chg_Hq4oBRTJ4r"
        )
        self.assertEqual(event.status, WebhookEvent.Status.RECEIVED)
        # Task will be dispatched via on_commit (verified in TransactionTestCase)

    def test_valid_event_has_correct_fields(self):
        """Created event populates all expected fields."""
        body = _flutterwave_body()
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, body)

        self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )

        event = WebhookEvent.objects.get()
        self.assertIsNotNone(event.id)
        self.assertIsNotNone(event.received_at)
        self.assertIsNone(event.processed_at)
        self.assertIsNone(event.error_message)

    # --- Invalid signature ---

    def test_invalid_signature_rejected(self):
        """A webhook with an incorrect signature is rejected."""
        body = _flutterwave_body()

        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE="a" * 44,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["detail"], "Invalid signature.")
        self.assertFalse(WebhookEvent.objects.exists())

    def test_missing_signature_rejected(self):
        """A webhook without a signature header is rejected."""
        body = _flutterwave_body()

        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(WebhookEvent.objects.exists())

    def test_empty_signature_rejected(self):
        """An empty signature header is rejected."""
        body = _flutterwave_body()

        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE="",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(WebhookEvent.objects.exists())

    # --- Duplicate handling ---

    @patch("apps.webhooks.views.process_webhook_event")
    def test_duplicate_webhook_returns_duplicate(self, mock_task):
        """Sending the same signed webhook twice returns duplicate."""
        body = _flutterwave_body()
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, body)

        # First request — accepted
        response1 = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )
        self.assertEqual(response1.status_code, status.HTTP_202_ACCEPTED)

        # Second request — duplicate
        response2 = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )
        self.assertEqual(response2.status_code, status.HTTP_200_OK)
        self.assertEqual(response2.data["status"], "duplicate")

        # Only one event in the database
        self.assertEqual(WebhookEvent.objects.count(), 1)

    # --- Malformed JSON ---

    def test_malformed_json_after_valid_signature_rejected(self):
        """If signature is valid but JSON is malformed, reject safely."""
        malformed_body = b"{invalid json"
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, malformed_body)

        response = self.client.post(
            self.url,
            data=malformed_body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Malformed JSON", response.data["detail"])
        self.assertFalse(WebhookEvent.objects.exists())

    # --- Missing configuration ---

    def test_missing_configuration_returns_500(self):
        """Missing FLUTTERWAVE_SECRET_HASH returns a safe 500 error."""
        self.patcher.stop()
        with patch.dict(
            os.environ, {"FLUTTERWAVE_SECRET_HASH": ""}, clear=False
        ):
            response = self.client.post(
                self.url,
                data=_flutterwave_body(),
                content_type="application/json",
            )

        self.assertEqual(
            response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR
        )
        self.assertIn("configuration", response.data["detail"].lower())
        self.assertNotIn(FLUTTERWAVE_SECRET, json.dumps(response.data))

    # --- HTTP method restrictions ---

    def test_get_rejected(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_put_rejected(self):
        response = self.client.put(
            self.url, data=b"{}", content_type="application/json"
        )
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_patch_rejected(self):
        response = self.client.patch(
            self.url, data=b"{}", content_type="application/json"
        )
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_delete_rejected(self):
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    # --- Signature verification ordering ---

    def test_invalid_signature_never_reaches_database(self):
        """Invalid webhooks never cause a database write."""
        body = _flutterwave_body()

        self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE="wrong",
        )

        self.assertEqual(WebhookEvent.objects.count(), 0)

    def test_modified_payload_rejected(self):
        """A valid signature for a modified payload is rejected."""
        body = _flutterwave_body()
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, body)

        modified_body = body.replace(b"2500", b"9999")

        response = self.client.post(
            self.url,
            data=modified_body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(WebhookEvent.objects.exists())

    # --- Response consistency ---

    @patch("apps.webhooks.views.process_webhook_event")
    def test_accepted_response_format(self, mock_task):
        body = _flutterwave_body()
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, body)

        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )

        self.assertEqual(response.data["status"], "accepted")
        self.assertIn("event_id", response.data)
        import uuid
        uuid.UUID(response.data["event_id"])

    def test_duplicate_response_format(self):
        body = _flutterwave_body()
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, body)

        self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )

        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )

        self.assertEqual(response.data, {"status": "duplicate"})


# ===========================================================================
# Cross-cutting concern tests
# ===========================================================================


class SignatureVerificationOrderingTest(TestCase):
    """Ensure signature verification happens before payload processing."""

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

    def test_paystack_signature_checked_before_json_parsing(self):
        """Invalid signature → 400, even if JSON is valid."""
        body = _paystack_body()

        response = self.client.post(
            "/api/v1/webhooks/paystack/",
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE="wrong",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(WebhookEvent.objects.exists())

    def test_flutterwave_signature_checked_before_json_parsing(self):
        """Invalid signature → 400, even if JSON is valid."""
        body = _flutterwave_body()

        response = self.client.post(
            "/api/v1/webhooks/flutterwave/",
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE="wrong",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(WebhookEvent.objects.exists())


class DatabaseSafetyTest(TestCase):
    """Ensure invalid webhooks never cause database writes."""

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

    def test_paystack_invalid_sig_never_writes(self):
        self.client.post(
            "/api/v1/webhooks/paystack/",
            data=_paystack_body(),
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE="wrong",
        )
        self.assertEqual(WebhookEvent.objects.count(), 0)

    def test_flutterwave_invalid_sig_never_writes(self):
        self.client.post(
            "/api/v1/webhooks/flutterwave/",
            data=_flutterwave_body(),
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE="wrong",
        )
        self.assertEqual(WebhookEvent.objects.count(), 0)

    def test_paystack_malformed_json_never_writes(self):
        malformed_body = b"not json at all"
        sig = _compute_paystack_signature(PAYSTACK_SECRET, malformed_body)
        self.client.post(
            "/api/v1/webhooks/paystack/",
            data=malformed_body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )
        self.assertEqual(WebhookEvent.objects.count(), 0)

    def test_flutterwave_malformed_json_never_writes(self):
        malformed_body = b"not json at all"
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, malformed_body)
        self.client.post(
            "/api/v1/webhooks/flutterwave/",
            data=malformed_body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )
        self.assertEqual(WebhookEvent.objects.count(), 0)


class DuplicateRaceConditionTest(TestCase):
    """Simulate race-condition duplicate scenarios."""

    def setUp(self):
        self.client = APIClient()
        self.url = "/api/v1/webhooks/paystack/"
        self.patcher = patch.dict(
            os.environ, {"PAYSTACK_SECRET_KEY": PAYSTACK_SECRET}
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_concurrent_duplicate_handled_by_constraint(self):
        """Simulate: another request inserted the same event between
        signature verification and our insert. The IntegrityError
        is caught and returns duplicate."""
        body = _paystack_body()
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)

        # Simulate another request already creating the same event
        # by pre-inserting with the same idempotency key.
        # We need to compute the actual idempotency key.
        from apps.webhooks.services.idempotency import generate_idempotency_key

        idem_key = generate_idempotency_key(
            WebhookEvent.Provider.PAYSTACK,
            PAYSTACK_PAYLOAD["event"],
            PAYSTACK_PAYLOAD,
        )
        WebhookEvent.objects.create(
            provider=WebhookEvent.Provider.PAYSTACK,
            event_type=PAYSTACK_PAYLOAD["event"],
            idempotency_key=idem_key,
            payload=PAYSTACK_PAYLOAD,
        )

        # Now our request should get duplicate, not a 500
        response = self.client.post(
            self.url,
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "duplicate")
        self.assertEqual(WebhookEvent.objects.count(), 1)

    def test_different_providers_same_key_do_not_conflict(self):
        """Same idempotency key for different providers creates two events."""
        # Create a Paystack event
        ps_body = _paystack_body()
        ps_sig = _compute_paystack_signature(PAYSTACK_SECRET, ps_body)
        self.client.post(
            "/api/v1/webhooks/paystack/",
            data=ps_body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=ps_sig,
        )

        # Create a Flutterwave event
        fw_body = _flutterwave_body()
        fw_sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, fw_body)
        self.patcher.stop()
        with patch.dict(
            os.environ, {"FLUTTERWAVE_SECRET_HASH": FLUTTERWAVE_SECRET}
        ):
            self.client.post(
                "/api/v1/webhooks/flutterwave/",
                data=fw_body,
                content_type="application/json",
                HTTP_FLUTTERWAVE_SIGNATURE=fw_sig,
            )

        # Both events exist — provider isolation holds
        self.assertEqual(WebhookEvent.objects.count(), 2)
        self.assertEqual(
            WebhookEvent.objects.filter(provider="paystack").count(), 1
        )
        self.assertEqual(
            WebhookEvent.objects.filter(provider="flutterwave").count(), 1
        )


class ResponseConsistencyTest(TestCase):
    """Ensure responses never expose secrets or sensitive details."""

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

    def test_invalid_sig_response_hides_secret(self):
        response = self.client.post(
            "/api/v1/webhooks/paystack/",
            data=_paystack_body(),
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE="wrong",
        )
        response_str = json.dumps(response.data)
        self.assertNotIn(PAYSTACK_SECRET, response_str)
        self.assertNotIn("sk_test", response_str)

    def test_config_error_response_hides_secret(self):
        self.patcher.stop()
        with patch.dict(os.environ, {"PAYSTACK_SECRET_KEY": ""}, clear=False):
            response = self.client.post(
                "/api/v1/webhooks/paystack/",
                data=_paystack_body(),
                content_type="application/json",
            )
        response_str = json.dumps(response.data)
        self.assertNotIn(PAYSTACK_SECRET, response_str)
        self.assertNotIn("sk_test", response_str)

    def test_malformed_json_response_hides_body(self):
        malformed_body = b"{bad"
        sig = _compute_paystack_signature(PAYSTACK_SECRET, malformed_body)
        response = self.client.post(
            "/api/v1/webhooks/paystack/",
            data=malformed_body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )
        response_str = json.dumps(response.data)
        self.assertNotIn("bad", response_str)


# ===========================================================================
# Task dispatch tests (TransactionTestCase)
# ===========================================================================


class WebhookTaskDispatchTest(TransactionTestCase):
    """Verify that process_webhook_event is dispatched via on_commit.

    Uses TransactionTestCase so that transaction.on_commit callbacks
    actually fire (TestCase rolls back, so on_commit never executes).
    """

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
    def test_paystack_dispatches_task_on_new_event(self, mock_task):
        """A new Paystack event triggers process_webhook_event.delay."""
        body = _paystack_body()
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)

        response = self.client.post(
            "/api/v1/webhooks/paystack/",
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        event = WebhookEvent.objects.get()
        mock_task.delay.assert_called_once_with(str(event.id))

    @patch("apps.webhooks.views.process_webhook_event")
    def test_flutterwave_dispatches_task_on_new_event(self, mock_task):
        """A new Flutterwave event triggers process_webhook_event.delay."""
        body = _flutterwave_body()
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, body)

        response = self.client.post(
            "/api/v1/webhooks/flutterwave/",
            data=body,
            content_type="application/json",
            HTTP_FLUTTERWAVE_SIGNATURE=sig,
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        event = WebhookEvent.objects.get()
        mock_task.delay.assert_called_once_with(str(event.id))

    @patch("apps.webhooks.views.process_webhook_event")
    def test_duplicate_does_not_dispatch_task(self, mock_task):
        """A duplicate webhook does NOT trigger a second task dispatch."""
        body = _paystack_body()
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)

        # First request — accepted, task dispatched
        self.client.post(
            "/api/v1/webhooks/paystack/",
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )
        self.assertEqual(mock_task.delay.call_count, 1)

        # Second request — duplicate, no new task
        self.client.post(
            "/api/v1/webhooks/paystack/",
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )
        self.assertEqual(mock_task.delay.call_count, 1)
        self.assertEqual(WebhookEvent.objects.count(), 1)


# ===========================================================================
# Dead-letter recovery endpoint tests
# ===========================================================================


class RecoverWebhookEventEndpointTest(TestCase):
    """Tests for POST /api/v1/webhooks/events/<event_id>/recover/"""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="testuser", password="testpass"
        )
        self.client.force_authenticate(user=self.user)

    def _create_dead_letter_event(self, **kwargs):
        """Create a WebhookEvent in DEAD_LETTER state."""
        defaults = {
            "provider": WebhookEvent.Provider.PAYSTACK,
            "event_type": "charge.success",
            "idempotency_key": os.urandom(16).hex(),
            "payload": {"event": "charge.success", "data": {"id": 1}},
            "status": WebhookEvent.Status.DEAD_LETTER,
            "retry_count": 3,
            "error_message": "timeout",
        }
        defaults.update(kwargs)
        return WebhookEvent.objects.create(**defaults)

    def _url(self, event_id):
        return f"/api/v1/webhooks/events/{event_id}/recover/"

    # --- Successful recovery ---

    def test_successful_recovery_returns_202(self):
        """A DEAD_LETTER event is recovered and returns 202 ACCEPTED."""
        event = self._create_dead_letter_event()

        response = self.client.post(self._url(event.id))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.data["status"], "recovered")
        self.assertEqual(response.data["event_id"], str(event.id))
        self.assertEqual(response.data["event_status"], WebhookEvent.Status.RECEIVED)

    def test_successful_recovery_resets_event_fields(self):
        """Recovery resets retry_count, error_message, and failed_at."""
        event = self._create_dead_letter_event()

        self.client.post(self._url(event.id))

        event.refresh_from_db()
        self.assertEqual(event.status, WebhookEvent.Status.RECEIVED)
        self.assertEqual(event.retry_count, 0)
        self.assertIsNone(event.error_message)
        self.assertIsNone(event.failed_at)
        self.assertIsNone(event.processed_at)

    @patch("apps.webhooks.tasks.process_webhook_event")
    def test_successful_recovery_dispatches_celery_task(self, mock_task):
        """Recovery triggers process_webhook_event.delay with the event ID."""
        event = self._create_dead_letter_event()

        self.client.post(self._url(event.id))

        mock_task.delay.assert_called_once_with(str(event.id))

    def test_response_contains_event_id(self):
        """The response includes the event_id as a UUID string."""
        import uuid as uuid_mod
        event = self._create_dead_letter_event()

        response = self.client.post(self._url(event.id))

        self.assertIn("event_id", response.data)
        uuid_mod.UUID(response.data["event_id"])

    # --- Non-existent event ---

    def test_nonexistent_event_returns_404(self):
        """A non-existent event ID returns 404 Not Found."""
        fake_id = "00000000-0000-0000-0000-000000000000"

        response = self.client.post(self._url(fake_id))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertIn("detail", response.data)

    # --- Non-dead-letter events ---

    def test_received_event_returns_400(self):
        """A RECEIVED event cannot be recovered — returns 400."""
        event = self._create_dead_letter_event(status=WebhookEvent.Status.RECEIVED)

        response = self.client.post(self._url(event.id))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("detail", response.data)
        self.assertIn("dead_letter", response.data["detail"].lower())

    def test_processing_event_returns_400(self):
        """A PROCESSING event cannot be recovered — returns 400."""
        event = self._create_dead_letter_event(status=WebhookEvent.Status.PROCESSING)

        response = self.client.post(self._url(event.id))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_processed_event_returns_400(self):
        """A PROCESSED event cannot be recovered — returns 400."""
        event = self._create_dead_letter_event(status=WebhookEvent.Status.PROCESSED)

        response = self.client.post(self._url(event.id))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_failed_event_returns_400(self):
        """A FAILED event cannot be recovered (only DEAD_LETTER) — returns 400."""
        event = self._create_dead_letter_event(status=WebhookEvent.Status.FAILED)

        response = self.client.post(self._url(event.id))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("apps.webhooks.tasks.process_webhook_event")
    def test_400_does_not_dispatch_task(self, mock_task):
        """Recovery failure does not trigger Celery dispatch."""
        event = self._create_dead_letter_event(status=WebhookEvent.Status.RECEIVED)

        self.client.post(self._url(event.id))
        mock_task.delay.assert_not_called()

    # --- HTTP method restrictions ---

    def test_get_rejected(self):
        """GET requests are rejected."""
        event = self._create_dead_letter_event()
        response = self.client.get(self._url(event.id))
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_put_rejected(self):
        """PUT requests are rejected."""
        event = self._create_dead_letter_event()
        response = self.client.put(self._url(event.id), data=b"{}", content_type="application/json")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_delete_rejected(self):
        """DELETE requests are rejected."""
        event = self._create_dead_letter_event()
        response = self.client.delete(self._url(event.id))
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    # --- Authentication ---

    def test_unauthenticated_request_returns_403(self):
        """Unauthenticated access to the recovery endpoint is denied."""
        unauth_client = APIClient()
        event = self._create_dead_letter_event()

        response = unauth_client.post(self._url(event.id))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_authenticated_user_can_recover(self):
        """An authenticated user can recover a dead-lettered event."""
        event = self._create_dead_letter_event()

        response = self.client.post(self._url(event.id))

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)


# ===========================================================================
# Rate limiting tests
# ===========================================================================


def _sign_paystack(payload_bytes):
    """Return a valid Paystack signature for the given raw bytes."""
    return hmac.new(
        PAYSTACK_SECRET.encode(), payload_bytes, hashlib.sha512
    ).hexdigest()


def _sign_flutterwave(payload_bytes):
    """Return a valid Flutterwave signature for the given raw bytes."""
    return base64.b64encode(
        hmac.new(
            FLUTTERWAVE_SECRET.encode(), payload_bytes, hashlib.sha256
        ).digest()
    ).decode()


@override_settings(WEBHOOK_INGESTION_RATE="3/minute")
class WebhookIngestionThrottleTest(TestCase):
    """Verify that the WebhookIngestionThrottle protects ingestion endpoints."""

    def setUp(self):
        self.client = APIClient()
        self.cache = django.core.cache.caches["default"]
        self.cache.clear()

    def _post_paystack(self):
        """Send a validly signed Paystack webhook and return the response."""
        payload_bytes = json.dumps(PAYSTACK_PAYLOAD).encode()
        sig = _sign_paystack(payload_bytes)
        with patch.dict(
            os.environ, {"PAYSTACK_SECRET_KEY": PAYSTACK_SECRET}
        ):
            return self.client.post(
                "/api/v1/webhooks/paystack/",
                data=payload_bytes,
                content_type="application/json",
                HTTP_X_PAYSTACK_SIGNATURE=sig,
            )

    def _post_flutterwave(self):
        """Send a validly signed Flutterwave webhook and return the response."""
        payload_bytes = json.dumps(FLUTTERWAVE_PAYLOAD).encode()
        sig = _sign_flutterwave(payload_bytes)
        with patch.dict(
            os.environ, {"FLUTTERWAVE_SECRET_HASH": FLUTTERWAVE_SECRET}
        ):
            return self.client.post(
                "/api/v1/webhooks/flutterwave/",
                data=payload_bytes,
                content_type="application/json",
                HTTP_FLUTTERWAVE_SIGNATURE=sig,
            )

    # --- Happy path: requests under the limit succeed ---

    def test_requests_under_limit_are_accepted(self):
        """Requests below the throttle limit return 202 or 200."""
        for _ in range(3):
            response = self._post_paystack()
            self.assertIn(
                response.status_code,
                [status.HTTP_202_ACCEPTED, status.HTTP_200_OK],
            )

    # --- Exceeding the limit returns 429 ---

    def test_exceeding_limit_returns_429(self):
        """Requests beyond the throttle limit receive 429 Too Many Requests."""
        for _ in range(3):
            self._post_paystack()

        response = self._post_paystack()
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    # --- Throttle applies to both providers ---

    def test_throttle_applies_to_flutterwave(self):
        """The Flutterwave ingestion endpoint is also throttled."""
        for _ in range(3):
            self._post_flutterwave()

        response = self._post_flutterwave()
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    # --- Unrelated endpoints are NOT throttled ---

    def test_health_endpoint_not_throttled(self):
        """The /health/ endpoint is not affected by webhook throttling."""
        for _ in range(10):
            response = self.client.get("/health/")
            self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_recovery_endpoint_not_throttled(self):
        """The recovery endpoint is not affected by webhook throttling."""
        user = User.objects.create_user(username="throttle_test", password="pass")
        self.client.force_authenticate(user=user)
        fake_id = "00000000-0000-0000-0000-000000000000"

        for _ in range(10):
            response = self.client.post(
                f"/api/v1/webhooks/events/{fake_id}/recover/"
            )
            # 404 (not found) is fine — the point is no429
            self.assertNotEqual(
                response.status_code, status.HTTP_429_TOO_MANY_REQUESTS
            )

    # --- 429 response contains Retry-After header ---

    def test_429_response_has_retry_after(self):
        """A throttled response includes a Retry-After header."""
        for _ in range(3):
            self._post_paystack()

        response = self._post_paystack()
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertIn("Retry-After", response.headers)

    # --- Cross-provider sharing ---

    def test_throttle_shares_bucket_across_providers(self):
        """Paystack and Flutterwave share the same IP-based throttle bucket."""
        # Exhaust the bucket with Paystack requests
        for _ in range(3):
            self._post_paystack()

        # Flutterwave is also throttled (same IP, same scope)
        response = self._post_flutterwave()
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
