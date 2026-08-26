"""Custom throttle for webhook ingestion endpoints.

Reads the rate directly from Django settings (WEBHOOK_INGESTION_RATE)
rather than relying on DRF's nested REST_FRAMEWORK.DEFAULT_THROTTLE_RATES,
which can be tricky to override in tests.
"""

from django.conf import settings
from rest_framework.throttling import AnonRateThrottle


class WebhookIngestionThrottle(AnonRateThrottle):
    """Rate-limit anonymous requests to webhook ingestion endpoints.

    Rate is configured via ``WEBHOOK_INGESTION_RATE`` in Django settings,
    falling back to ``100/minute``.
    """

    scope = "webhook_ingestion"

    def get_rate(self):
        """Read the throttle rate from Django settings directly."""
        return getattr(settings, "WEBHOOK_INGESTION_RATE", "100/minute")
