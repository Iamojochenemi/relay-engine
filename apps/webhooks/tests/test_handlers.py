"""Unit tests for the webhook event handler layer."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from django.test import TestCase

from apps.webhooks.exceptions import WebhookProcessingError
from apps.webhooks.services.handlers import dispatch
from apps.webhooks.services.handlers.paystack import handle_charge_success
from apps.webhooks.services.normalization import NormalizedWebhookEvent


def _make_normalized(**overrides) -> NormalizedWebhookEvent:
    """Create a NormalizedWebhookEvent with sensible defaults."""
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

        mock_logger.info.assert_called_once()
        # logger.info(format_string, *args) — args are separate from the format string
        args = mock_logger.info.call_args[0]
        self.assertEqual(args[1], "42")
        self.assertEqual(args[2], "ref_42")
        self.assertEqual(args[3], 10000)
        self.assertEqual(args[4], "NGN")

    def test_handler_returns_cleanly(self):
        """The handler completes without raising."""
        event = _make_normalized()
        handle_charge_success(event)  # Should not raise

    def test_handler_handles_none_optional_fields(self):
        """The handler works when optional fields are None."""
        event = _make_normalized(
            provider_event_id=None,
            reference=None,
            amount=None,
            currency=None,
        )
        handle_charge_success(event)  # Should not raise
