from django.urls import path

from apps.webhooks.views import (
    flutterwave_webhook,
    paystack_webhook,
    recover_webhook_event,
)

urlpatterns = [
    path(
        "webhooks/paystack/",
        paystack_webhook,
        name="webhook-paystack",
    ),
    path(
        "webhooks/flutterwave/",
        flutterwave_webhook,
        name="webhook-flutterwave",
    ),
    path(
        "webhooks/events/<uuid:event_id>/recover/",
        recover_webhook_event,
        name="webhook-event-recover",
    ),
]
