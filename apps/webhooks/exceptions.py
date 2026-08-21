class IdempotencyKeyError(Exception):
    """Raised when a reliable idempotency key cannot be constructed from the payload."""


class SignatureConfigurationError(Exception):
    """Raised when a provider's signing secret is missing from the environment."""
