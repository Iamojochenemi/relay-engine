"""
Unit tests for webhook signature verification.

Each provider's tests are isolated in their own TestCase so that
environment variable fixtures do not leak across test classes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from unittest.mock import patch

from django.test import TestCase, override_settings

from apps.webhooks.exceptions import SignatureConfigurationError
from apps.webhooks.models import WebhookEvent
from apps.webhooks.services.signature import (
    _verify_flutterwave_signature,
    _verify_paystack_signature,
    verify_webhook_signature,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

PAYSTACK_SECRET = "sk_test_abc123secretkey"
FLUTTERWAVE_SECRET = "FLWSECK-abc123secret-hash"


def _compute_paystack_signature(secret: str, body: bytes) -> str:
    """Compute the Paystack HMAC SHA-512 hex signature for testing."""
    return hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha512,
    ).hexdigest()


def _compute_flutterwave_signature(secret: str, body: bytes) -> str:
    """Compute the Flutterwave HMAC SHA-256 base64 signature for testing."""
    digest = hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode("utf-8")


# Realistic test fixtures
PAYSTACK_BODY = json.dumps(
    {
        "event": "charge.success",
        "data": {
            "id": 283498123,
            "status": "success",
            "reference": "qzgbopkut8",
            "amount": 50000,
        },
    },
    separators=(",", ":"),
).encode("utf-8")

FLUTTERWAVE_BODY = json.dumps(
    {
        "id": "wbk_W5p6ktwU0jQ8RO4By860",
        "type": "charge.completed",
        "timestamp": 1735116884019,
        "data": {
            "id": "chg_Hq4oBRTJ4r",
            "status": "succeeded",
            "reference": "49c3c6f5-aedd-4443-9eb4-92c51758f04a",
            "amount": 2500,
            "currency": "KES",
        },
    },
    separators=(",", ":"),
).encode("utf-8")


# ===========================================================================
# Paystack signature tests
# ===========================================================================


class PaystackSignatureTest(TestCase):
    """Unit tests for ``_verify_paystack_signature``."""

    def setUp(self):
        self.patcher = patch.dict(
            os.environ, {"PAYSTACK_SECRET_KEY": PAYSTACK_SECRET}
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    # --- Happy path ---

    def test_valid_signature_returns_true(self):
        sig = _compute_paystack_signature(PAYSTACK_SECRET, PAYSTACK_BODY)
        headers = {"x-paystack-signature": sig}
        self.assertTrue(
            _verify_paystack_signature(PAYSTACK_BODY, headers),
        )

    def test_valid_signature_with_realistic_body(self):
        """Full realistic Paystack payload verifies correctly."""
        body = PAYSTACK_BODY
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)
        self.assertTrue(
            _verify_paystack_signature(body, {"x-paystack-signature": sig}),
        )

    # --- Invalid signature ---

    def test_incorrect_signature_returns_false(self):
        headers = {"x-paystack-signature": "a" * 128}
        self.assertFalse(
            _verify_paystack_signature(PAYSTACK_BODY, headers),
        )

    def test_empty_signature_header_returns_false(self):
        self.assertFalse(
            _verify_paystack_signature(PAYSTACK_BODY, {}),
        )

    def test_empty_string_signature_returns_false(self):
        self.assertFalse(
            _verify_paystack_signature(
                PAYSTACK_BODY, {"x-paystack-signature": ""}
            ),
        )

    # --- Modified payload ---

    def test_modified_payload_returns_false(self):
        """Signature computed against original body fails for modified body."""
        sig = _compute_paystack_signature(PAYSTACK_SECRET, PAYSTACK_BODY)
        modified_body = PAYSTACK_BODY.replace(b"50000", b"99999")
        headers = {"x-paystack-signature": sig}
        self.assertFalse(
            _verify_paystack_signature(modified_body, headers),
        )

    # --- Raw body used directly ---

    def test_raw_body_bytes_used_for_computation(self):
        """Verification uses the exact bytes passed in — no parsing."""
        body = b'{"key":"value","num":42}'
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)
        headers = {"x-paystack-signature": sig}
        self.assertTrue(_verify_paystack_signature(body, headers))

    def test_extra_whitespace_in_body_changes_result(self):
        """Different whitespace means different bytes → different signature."""
        body_no_space = b'{"key":"value"}'
        body_with_space = b'{ "key":"value" }'
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body_no_space)
        headers = {"x-paystack-signature": sig}
        self.assertFalse(
            _verify_paystack_signature(body_with_space, headers),
        )

    # --- Timing-safe comparison ---

    def test_uses_timing_safe_comparison(self):
        """Verify hmac.compare_digest is used (no short-circuit on first char)."""
        from apps.webhooks.services import signature as sig_mod

        sig = _compute_paystack_signature(PAYSTACK_SECRET, PAYSTACK_BODY)
        headers = {"x-paystack-signature": sig}

        with patch.object(hmac, "compare_digest", wraps=hmac.compare_digest) as mock_cmp:
            _verify_paystack_signature(PAYSTACK_BODY, headers)
            mock_cmp.assert_called_once()

    # --- Missing secret ---

    def test_missing_secret_raises_configuration_error(self):
        self.patcher.stop()
        with patch.dict(os.environ, {"PAYSTACK_SECRET_KEY": ""}, clear=False):
            with self.assertRaises(SignatureConfigurationError) as ctx:
                _verify_paystack_signature(PAYSTACK_BODY, {})
            # Must not leak the actual secret value in the message
            self.assertNotIn(PAYSTACK_SECRET, str(ctx.exception))

    def test_empty_secret_raises_configuration_error(self):
        self.patcher.stop()
        with patch.dict(os.environ, {"PAYSTACK_SECRET_KEY": ""}, clear=False):
            with self.assertRaises(SignatureConfigurationError):
                _verify_paystack_signature(PAYSTACK_BODY, {})

    # --- Edge cases ---

    def test_empty_body(self):
        body = b""
        sig = _compute_paystack_signature(PAYSTACK_SECRET, body)
        headers = {"x-paystack-signature": sig}
        self.assertTrue(_verify_paystack_signature(body, headers))

    def test_empty_body_wrong_signature(self):
        self.assertFalse(
            _verify_paystack_signature(b"", {"x-paystack-signature": "abc"})
        )


# ===========================================================================
# Flutterwave signature tests
# ===========================================================================


class FlutterwaveSignatureTest(TestCase):
    """Unit tests for ``_verify_flutterwave_signature``."""

    def setUp(self):
        self.patcher = patch.dict(
            os.environ, {"FLUTTERWAVE_SECRET_HASH": FLUTTERWAVE_SECRET}
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    # --- Happy path ---

    def test_valid_signature_returns_true(self):
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, FLUTTERWAVE_BODY)
        headers = {"flutterwave-signature": sig}
        self.assertTrue(
            _verify_flutterwave_signature(FLUTTERWAVE_BODY, headers),
        )

    def test_valid_signature_with_realistic_body(self):
        """Full realistic Flutterwave payload verifies correctly."""
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, FLUTTERWAVE_BODY)
        self.assertTrue(
            _verify_flutterwave_signature(
                FLUTTERWAVE_BODY, {"flutterwave-signature": sig}
            ),
        )

    # --- Invalid signature ---

    def test_incorrect_signature_returns_false(self):
        headers = {"flutterwave-signature": "a" * 44}
        self.assertFalse(
            _verify_flutterwave_signature(FLUTTERWAVE_BODY, headers),
        )

    def test_empty_signature_header_returns_false(self):
        self.assertFalse(
            _verify_flutterwave_signature(FLUTTERWAVE_BODY, {}),
        )

    def test_empty_string_signature_returns_false(self):
        self.assertFalse(
            _verify_flutterwave_signature(
                FLUTTERWAVE_BODY, {"flutterwave-signature": ""}
            ),
        )

    # --- Modified payload ---

    def test_modified_payload_returns_false(self):
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, FLUTTERWAVE_BODY)
        modified_body = FLUTTERWAVE_BODY.replace(b"2500", b"9999")
        headers = {"flutterwave-signature": sig}
        self.assertFalse(
            _verify_flutterwave_signature(modified_body, headers),
        )

    # --- Raw body used directly ---

    def test_raw_body_bytes_used_for_computation(self):
        body = b'{"id":"chg_test","status":"succeeded"}'
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, body)
        headers = {"flutterwave-signature": sig}
        self.assertTrue(
            _verify_flutterwave_signature(body, headers),
        )

    def test_extra_whitespace_in_body_changes_result(self):
        body_no_space = b'{"key":"value"}'
        body_with_space = b'{ "key":"value" }'
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, body_no_space)
        headers = {"flutterwave-signature": sig}
        self.assertFalse(
            _verify_flutterwave_signature(body_with_space, headers),
        )

    # --- Timing-safe comparison ---

    def test_uses_timing_safe_comparison(self):
        from apps.webhooks.services import signature as sig_mod

        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, FLUTTERWAVE_BODY)
        headers = {"flutterwave-signature": sig}

        with patch.object(hmac, "compare_digest", wraps=hmac.compare_digest) as mock_cmp:
            _verify_flutterwave_signature(FLUTTERWAVE_BODY, headers)
            mock_cmp.assert_called_once()

    # --- Missing secret ---

    def test_missing_secret_raises_configuration_error(self):
        self.patcher.stop()
        with patch.dict(os.environ, {"FLUTTERWAVE_SECRET_HASH": ""}, clear=False):
            with self.assertRaises(SignatureConfigurationError) as ctx:
                _verify_flutterwave_signature(FLUTTERWAVE_BODY, {})
            self.assertNotIn(FLUTTERWAVE_SECRET, str(ctx.exception))

    def test_empty_secret_raises_configuration_error(self):
        self.patcher.stop()
        with patch.dict(os.environ, {"FLUTTERWAVE_SECRET_HASH": ""}, clear=False):
            with self.assertRaises(SignatureConfigurationError):
                _verify_flutterwave_signature(FLUTTERWAVE_BODY, {})

    # --- Base64 encoding ---

    def test_signature_is_base64_encoded(self):
        """Flutterwave signatures are base64, not hex."""
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, FLUTTERWAVE_BODY)
        # Base64 strings can contain +, /, = — hex cannot
        # Verify it's valid base64
        decoded = base64.b64decode(sig)
        self.assertIsInstance(decoded, bytes)

    def test_hex_encoded_signature_rejected(self):
        """A hex-encoded digest must NOT pass for base64-encoded signatures."""
        # Compute raw hex instead of base64
        hex_sig = hmac.new(
            FLUTTERWAVE_SECRET.encode("utf-8"),
            FLUTTERWAVE_BODY,
            hashlib.sha256,
        ).hexdigest()
        headers = {"flutterwave-signature": hex_sig}
        self.assertFalse(
            _verify_flutterwave_signature(FLUTTERWAVE_BODY, headers),
        )

    # --- Edge cases ---

    def test_empty_body(self):
        body = b""
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, body)
        headers = {"flutterwave-signature": sig}
        self.assertTrue(_verify_flutterwave_signature(body, headers))

    def test_empty_body_wrong_signature(self):
        self.assertFalse(
            _verify_flutterwave_signature(b"", {"flutterwave-signature": "abc"})
        )


# ===========================================================================
# Cross-provider isolation tests
# ===========================================================================


class CrossProviderIsolationTest(TestCase):
    """Ensure provider-specific logic does not leak across providers."""

    def setUp(self):
        self.patcher = patch.dict(
            os.environ,
            {
                "PAYSTACK_SECRET_KEY": PAYSTACK_SECRET,
                "FLUTTERWAVE_SECRET_HASH": FLUTTERWAVE_SECRET,
            },
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_paystack_secret_not_used_for_flutterwave(self):
        """Paystack signing with its own secret → Flutterwave rejects."""
        sig = _compute_paystack_signature(PAYSTACK_SECRET, FLUTTERWAVE_BODY)
        headers = {"flutterwave-signature": sig}
        self.assertFalse(
            _verify_flutterwave_signature(FLUTTERWAVE_BODY, headers),
        )

    def test_flutterwave_secret_not_used_for_paystack(self):
        """Flutterwave signing with its own secret → Paystack rejects."""
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, PAYSTACK_BODY)
        headers = {"x-paystack-signature": sig}
        self.assertFalse(
            _verify_paystack_signature(PAYSTACK_BODY, headers),
        )

    def test_different_algorithms_dont_cross_validate(self):
        """Paystack uses SHA-512/hex, Flutterwave uses SHA-256/base64."""
        # Sign with Paystack's SHA-512/hex
        ps_sig = hmac.new(
            PAYSTACK_SECRET.encode("utf-8"),
            PAYSTACK_BODY,
            hashlib.sha512,
        ).hexdigest()
        # Flutterwave expects SHA-256/base64 — hex string should fail
        self.assertFalse(
            _verify_flutterwave_signature(
                PAYSTACK_BODY, {"flutterwave-signature": ps_sig}
            ),
        )


# ===========================================================================
# Malformed / empty input tests
# ===========================================================================


class MalformedInputTest(TestCase):
    """Handle garbage, empty, and edge-case inputs safely."""

    def setUp(self):
        self.patcher = patch.dict(
            os.environ,
            {
                "PAYSTACK_SECRET_KEY": PAYSTACK_SECRET,
                "FLUTTERWAVE_SECRET_HASH": FLUTTERWAVE_SECRET,
            },
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_empty_body_rejected_with_wrong_paystack_sig(self):
        self.assertFalse(
            _verify_paystack_signature(b"", {"x-paystack-signature": "not-a-sig"})
        )

    def test_empty_body_rejected_with_wrong_flutterwave_sig(self):
        self.assertFalse(
            _verify_flutterwave_signature(
                b"", {"flutterwave-signature": "not-a-sig"}
            ),
        )

    def test_binary_garbage_body_rejected(self):
        garbage = os.urandom(256)
        self.assertFalse(
            _verify_paystack_signature(garbage, {"x-paystack-signature": "abc"})
        )
        self.assertFalse(
            _verify_flutterwave_signature(
                garbage, {"flutterwave-signature": "abc"}
            ),
        )

    def test_unicode_body_rejected_with_wrong_sig(self):
        body = "🎉💰 payment".encode("utf-8")
        self.assertFalse(
            _verify_paystack_signature(body, {"x-paystack-signature": "x"})
        )


# ===========================================================================
# Secret-leakage tests
# ===========================================================================


class SecretLeakageTest(TestCase):
    """Ensure secrets never appear in exception messages."""

    def test_paystack_config_error_hides_secret(self):
        with patch.dict(
            os.environ, {"PAYSTACK_SECRET_KEY": PAYSTACK_SECRET}
        ):
            # Simulate missing secret by setting it to empty
            with patch.dict(os.environ, {"PAYSTACK_SECRET_KEY": ""}, clear=False):
                with self.assertRaises(SignatureConfigurationError) as ctx:
                    _verify_paystack_signature(PAYSTACK_BODY, {})
                msg = str(ctx.exception)
                self.assertNotIn(PAYSTACK_SECRET, msg)
                self.assertNotIn("sk_test", msg)

    def test_flutterwave_config_error_hides_secret(self):
        with patch.dict(
            os.environ, {"FLUTTERWAVE_SECRET_HASH": FLUTTERWAVE_SECRET}
        ):
            # Simulate missing secret by setting it to empty
            with patch.dict(os.environ, {"FLUTTERWAVE_SECRET_HASH": ""}, clear=False):
                with self.assertRaises(SignatureConfigurationError) as ctx:
                    _verify_flutterwave_signature(FLUTTERWAVE_BODY, {})
                msg = str(ctx.exception)
                self.assertNotIn(FLUTTERWAVE_SECRET, msg)
                self.assertNotIn("FLWSECK", msg)


# ===========================================================================
# Public API tests (verify_webhook_signature)
# ===========================================================================


class VerifyWebhookSignaturePublicAPITest(TestCase):
    """Tests for the public ``verify_webhook_signature`` function."""

    def setUp(self):
        self.patcher = patch.dict(
            os.environ,
            {
                "PAYSTACK_SECRET_KEY": PAYSTACK_SECRET,
                "FLUTTERWAVE_SECRET_HASH": FLUTTERWAVE_SECRET,
            },
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    # --- Paystack via public API ---

    def test_paystack_valid_via_public_api(self):
        sig = _compute_paystack_signature(PAYSTACK_SECRET, PAYSTACK_BODY)
        result = verify_webhook_signature(
            WebhookEvent.Provider.PAYSTACK,
            PAYSTACK_BODY,
            {"x-paystack-signature": sig},
        )
        self.assertTrue(result)

    def test_paystack_invalid_via_public_api(self):
        result = verify_webhook_signature(
            WebhookEvent.Provider.PAYSTACK,
            PAYSTACK_BODY,
            {"x-paystack-signature": "wrong"},
        )
        self.assertFalse(result)

    # --- Flutterwave via public API ---

    def test_flutterwave_valid_via_public_api(self):
        sig = _compute_flutterwave_signature(FLUTTERWAVE_SECRET, FLUTTERWAVE_BODY)
        result = verify_webhook_signature(
            WebhookEvent.Provider.FLUTTERWAVE,
            FLUTTERWAVE_BODY,
            {"flutterwave-signature": sig},
        )
        self.assertTrue(result)

    def test_flutterwave_invalid_via_public_api(self):
        result = verify_webhook_signature(
            WebhookEvent.Provider.FLUTTERWAVE,
            FLUTTERWAVE_BODY,
            {"flutterwave-signature": "wrong"},
        )
        self.assertFalse(result)

    # --- Unknown provider ---

    def test_unknown_provider_raises_value_error(self):
        with self.assertRaises(ValueError) as ctx:
            verify_webhook_signature("unknown", b"body", {})
        msg = str(ctx.exception)
        self.assertIn("unknown", msg.lower())
        self.assertIn("paystack", msg.lower())
        self.assertIn("flutterwave", msg.lower())

    # --- Configuration errors propagate ---

    def test_missing_paystack_secret_raises(self):
        self.patcher.stop()
        with patch.dict(os.environ, {"PAYSTACK_SECRET_KEY": ""}, clear=False):
            with self.assertRaises(SignatureConfigurationError):
                verify_webhook_signature(
                    WebhookEvent.Provider.PAYSTACK,
                    PAYSTACK_BODY,
                    {"x-paystack-signature": "anything"},
                )

    def test_missing_flutterwave_secret_raises(self):
        self.patcher.stop()
        with patch.dict(os.environ, {"FLUTTERWAVE_SECRET_HASH": ""}, clear=False):
            with self.assertRaises(SignatureConfigurationError):
                verify_webhook_signature(
                    WebhookEvent.Provider.FLUTTERWAVE,
                    FLUTTERWAVE_BODY,
                    {"flutterwave-signature": "anything"},
                )
