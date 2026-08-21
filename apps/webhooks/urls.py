from django.urls import path

from apps.webhooks.views import flutterwave_webhook, paystack_webhook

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
]
