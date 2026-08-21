"""
Webhook signature verification for payment providers.

Provider-specific verification isolates each provider's mechanism
without abstract base classes or factories.  Adding a new provider
means adding a new ``_verify_<provider>_signature`` function and
registering it in the ``_VERIFIERS`` dict at the bottom of this module.

Public API
----------
``verify_webhook_signature(provider, raw_body, headers)``
    Returns ``True`` when the signature is valid, ``False`` otherwise.
    Raises ``SignatureConfigurationError`` when the provider's secret
    is missing from the environment — a misconfiguration that must be
    caught at deploy-time, not silently swallowed per-request.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from typing import Mapping

from apps.webhooks.exceptions import SignatureConfigurationError
from apps.webhooks.models import WebhookEvent


# ---------------------------------------------------------------------------
# Provider-specific verifiers
# ---------------------------------------------------------------------------


def _verify_paystack_signature(
    raw_body: bytes,
    headers: Mapping[str, str],
) -> bool:
    """Verify a Paystack webhook signature.

    Mechanism (per https://paystack.com/docs/payments/webhooks/):
        - Algorithm: HMAC SHA-512
        - Key:       the merchant's secret key (``PAYSTACK_SECRET_KEY``)
        - Input:     the raw JSON request body
        - Header:    ``x-paystack-signature`` (hex-encoded digest)

    Security notes:
        - Uses ``hmac.compare_digest`` for timing-safe comparison.
        - Works from the raw ``bytes`` — no JSON parsing/re-serialization.
        - The secret is never logged or included in exception messages.
    """
    secret = os.environ.get("PAYSTACK_SECRET_KEY")
    if not secret:
        raise SignatureConfigurationError(
            "Paystack secret key is not configured. "
            "Set the PAYSTACK_SECRET_KEY environment variable."
        )

    signature_header = headers.get("x-paystack-signature", "")

    computed = hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha512,
    ).hexdigest()

    return hmac.compare_digest(computed, signature_header)


def _verify_flutterwave_signature(
    raw_body: bytes,
    headers: Mapping[str, str],
) -> bool:
    """Verify a Flutterwave webhook signature.

    Mechanism (per https://developer.flutterwave.com/docs/webhooks):
        - Algorithm: HMAC SHA-256
        - Key:       the merchant's secret hash (``FLUTTERWAVE_SECRET_HASH``)
        - Input:     the raw request body (as a UTF-8 string)
        - Header:    ``flutterwave-signature`` (base64-encoded digest)

    Security notes:
        - Uses ``hmac.compare_digest`` for timing-safe comparison.
        - Works from the raw ``bytes`` — no JSON parsing/re-serialization.
        - The secret is never logged or included in exception messages.
    """
    secret = os.environ.get("FLUTTERWAVE_SECRET_HASH")
    if not secret:
        raise SignatureConfigurationError(
            "Flutterwave secret hash is not configured. "
            "Set the FLUTTERWAVE_SECRET_HASH environment variable."
        )

    signature_header = headers.get("flutterwave-signature", "")

    computed = hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).digest()

    computed_b64 = base64.b64encode(computed).decode("utf-8")

    return hmac.compare_digest(computed_b64, signature_header)


# ---------------------------------------------------------------------------
# Provider registry
# ---------------------------------------------------------------------------

_VERIFIERS = {
    WebhookEvent.Provider.PAYSTACK: _verify_paystack_signature,
    WebhookEvent.Provider.FLUTTERWAVE: _verify_flutterwave_signature,
}

# Canonical header name each provider expects.
_PROVIDER_HEADERS = {
    WebhookEvent.Provider.PAYSTACK: "x-paystack-signature",
    WebhookEvent.Provider.FLUTTERWAVE: "flutterwave-signature",
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def verify_webhook_signature(
    provider: str,
    raw_body: bytes,
    headers: Mapping[str, str],
) -> bool:
    """Verify that a webhook request was signed by the claimed provider.

    Parameters
    ----------
    provider:
        Provider slug (must match a ``WebhookEvent.Provider`` value).
    raw_body:
        The raw HTTP request body as bytes.  Never parsed or re-serialized.
    headers:
        HTTP request headers (case-insensitive mapping expected).

    Returns
    -------
    bool
        ``True`` if the signature is valid, ``False`` otherwise.

    Raises
    ------
    SignatureConfigurationError
        If the provider's signing secret is not set in the environment.
        This is a system-level misconfiguration — not a per-request
        validation failure — so it must fail loudly rather than
        silently returning ``False``.
    ValueError
        If the ``provider`` slug is not recognised.

    Design rationale
    ----------------
    Returning ``False`` for invalid signatures keeps the caller's
    logic simple: ``if not verify_webhook_signature(...): reject``.

    Raising an exception for *missing* secrets (rather than returning
    ``False``) is intentional.  A missing secret means the deployment
    is misconfigured — every request would be rejected, and the real
    bug would be buried in logs as generic 401s.  Raising immediately
    surfaces the root cause.
    """
    verifier = _VERIFIERS.get(provider)
    if verifier is None:
        available = ", ".join(sorted(_VERIFIERS))
        raise ValueError(
            f"Unknown provider '{provider}'. "
            f"Available providers: {available}."
        )

    return verifier(raw_body, headers)
