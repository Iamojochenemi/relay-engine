import uuid

from django.db import models


class WebhookEvent(models.Model):
    """A single webhook delivery received from an external payment provider."""

    class Provider(models.TextChoices):
        PAYSTACK = "paystack", "Paystack"
        FLUTTERWAVE = "flutterwave", "Flutterwave"

    class Status(models.TextChoices):
        RECEIVED = "received", "Received"
        PROCESSING = "processing", "Processing"
        PROCESSED = "processed", "Processed"
        FAILED = "failed", "Failed"
        DEAD_LETTER = "dead_letter", "Dead Letter"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    provider = models.CharField(
        max_length=50,
        choices=Provider.choices,
        help_text="Payment provider that sent the webhook.",
    )
    event_type = models.CharField(
        max_length=255,
        help_text="Provider's event type (e.g. charge.success, payment.failed).",
    )
    provider_event_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Event ID supplied by the provider, if available.",
    )
    idempotency_key = models.CharField(
        max_length=255,
        help_text="RelayEngine's deduplication fingerprint.",
    )
    payload = models.JSONField(
        help_text="Original webhook request body.",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.RECEIVED,
        help_text="Processing status of this webhook event.",
    )
    received_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When this webhook was first recorded.",
    )
    processed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When successful processing completed.",
    )
    error_message = models.TextField(
        null=True,
        blank=True,
        help_text="Processing failure information.",
    )
    retry_count = models.PositiveIntegerField(
        default=0,
        help_text="Number of processing retry attempts.",
    )
    failed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When processing permanently failed (FAILED or DEAD_LETTER).",
    )
    processing_started_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the event transitioned to PROCESSING. Used to detect stale events.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "idempotency_key"],
                name="uniq_webhook_provider_idempotency_key",
            ),
        ]
        indexes = [
            models.Index(fields=["provider"], name="idx_webhook_provider"),
            models.Index(fields=["status"], name="idx_webhook_status"),
            models.Index(fields=["received_at"], name="idx_webhook_received_at"),
            models.Index(fields=["processing_started_at"], name="idx_webhook_processing_started"),
        ]
        ordering = ["-received_at"]

    def __str__(self):
        return f"[{self.provider}] {self.event_type} ({self.status})"


class TransactionRecord(models.Model):
    """Durable record of a successfully processed transaction.

    Created by provider-specific handlers when a webhook event is
    successfully processed.  The unique constraint on
    ``(provider, provider_event_id)`` prevents duplicate business
    effects from duplicate webhook deliveries.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    webhook_event = models.ForeignKey(
        WebhookEvent,
        on_delete=models.PROTECT,
        related_name="transaction_records",
        help_text="The WebhookEvent that produced this record.",
    )
    provider = models.CharField(
        max_length=50,
        choices=WebhookEvent.Provider.choices,
        help_text="Payment provider that sent the original webhook.",
    )
    provider_event_id = models.CharField(
        max_length=255,
        help_text="Provider's unique event/transaction identifier.",
    )
    reference = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Provider's payment reference, if available.",
    )
    amount = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="Transaction amount in the smallest currency unit.",
    )
    currency = models.CharField(
        max_length=10,
        null=True,
        blank=True,
        help_text="ISO 4217 currency code.",
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When this record was created.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "provider_event_id"],
                name="uniq_transaction_provider_event_id",
            ),
        ]
        indexes = [
            models.Index(fields=["provider"], name="idx_transaction_provider"),
            models.Index(fields=["reference"], name="idx_transaction_reference"),
        ]
        ordering = ["-created_at"]

    def __str__(self):
        return f"TransactionRecord({self.provider}, {self.provider_event_id})"
