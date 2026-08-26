"""
Management command to recover WebhookEvents stuck in PROCESSING state.

When a Celery worker crashes after transitioning an event to PROCESSING but
before completing processing, the event can become permanently stuck.  This
command finds PROCESSING events older than the configured threshold and
resets them to RECEIVED so they re-enter the processing pipeline.

Usage:
    python manage.py recover_stale_events
    python manage.py recover_stale_events --threshold 15
    python manage.py recover_stale_events --dry-run

Operational trigger:
    Run via cron or a container health-check sidecar, e.g.:
        */5 * * * * python manage.py recover_stale_events
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.webhooks.models import WebhookEvent

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Recover WebhookEvents stuck in PROCESSING state beyond the "
        "stale threshold."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--threshold",
            type=int,
            default=None,
            help=(
                "Override the stale threshold in minutes.  "
                "Defaults to STALE_PROCESSING_THRESHOLD_MINUTES setting "
                "(or 10)."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report stale events without modifying them.",
        )

    def handle(self, *args, **options):
        threshold_minutes = (
            options["threshold"]
            if options["threshold"] is not None
            else getattr(settings, "STALE_PROCESSING_THRESHOLD_MINUTES", 10)
        )
        dry_run = options["dry_run"]

        cutoff = timezone.now() - timedelta(minutes=threshold_minutes)

        stale_events = WebhookEvent.objects.filter(
            status=WebhookEvent.Status.PROCESSING,
            processing_started_at__isnull=False,
            processing_started_at__lt=cutoff,
        ).order_by("processing_started_at")

        count = stale_events.count()

        if count == 0:
            self.stdout.write(
                self.style.SUCCESS(
                    f"No stale PROCESSING events found "
                    f"(threshold={threshold_minutes}m)."
                )
            )
            return

        self.stdout.write(
            self.style.WARNING(
                f"Found {count} stale PROCESSING event(s) "
                f"(threshold={threshold_minutes}m)."
            )
        )

        if dry_run:
            for event in stale_events:
                age = timezone.now() - event.processing_started_at
                self.stdout.write(
                    f"  [dry-run] {event.id} — {event.provider}/"
                    f"{event.event_type} — "
                    f"stuck for {age.total_seconds():.0f}s"
                )
            return

        recovered = 0
        for event in stale_events:
            if self._recover_event(event):
                recovered += 1

        self.stdout.write(
            self.style.SUCCESS(f"Recovered {recovered} stale event(s).")
        )

    def _recover_event(self, event: WebhookEvent) -> bool:
        """Atomically recover a single stale event.

        Uses ``select_for_update()`` so concurrent recovery workers
        and active Celery workers cannot interfere.

        Returns ``True`` if the event was recovered, ``False`` if it
        was skipped (e.g. already finished by another worker).
        """
        with transaction.atomic():
            locked_event = WebhookEvent.objects.select_for_update().get(
                pk=event.pk
            )

            # Re-check: the event may have transitioned since our
            # initial query (e.g. a slow Celery worker just finished).
            # ``>`` (not ``>=``): if timestamps are equal the event
            # hasn't been touched by another worker — recovery should
            # proceed.
            if (
                locked_event.status != WebhookEvent.Status.PROCESSING
                or locked_event.processing_started_at is None
                or locked_event.processing_started_at > event.processing_started_at
            ):
                logger.info(
                    "recover_stale_events: event %s no longer stale, "
                    "skipping.",
                    event.pk,
                )
                return False

            logger.warning(
                "recover_stale_events: recovering stale event %s "
                "(provider=%s, event_type=%s, stuck since %s)",
                event.pk,
                locked_event.provider,
                locked_event.event_type,
                locked_event.processing_started_at,
            )

            locked_event.status = WebhookEvent.Status.RECEIVED
            locked_event.processing_started_at = None
            locked_event.save(
                update_fields=["status", "processing_started_at"]
            )

        # Dispatch outside the atomic block so the task is queued
        # only after the status change is committed.
        from apps.webhooks.tasks import process_webhook_event

        process_webhook_event.delay(str(event.pk))
        return True
