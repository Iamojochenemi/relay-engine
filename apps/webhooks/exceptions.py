class IdempotencyKeyError(Exception):
    """Raised when a reliable idempotency key cannot be constructed from the payload."""


class SignatureConfigurationError(Exception):
    """Raised when a provider's signing secret is missing from the environment."""


class WebhookProcessingError(Exception):
    """Raised when webhook event processing fails permanently.

    This signals a non-retryable error.  The event will be marked
    FAILED immediately without consuming retry attempts.
    """


class RetryableWebhookError(Exception):
    """Raised when webhook event processing fails transiently.

    This signals a retryable error.  The Celery task will schedule
    a retry with exponential backoff up to the configured maximum.
    """
