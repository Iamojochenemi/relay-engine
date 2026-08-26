"""Tests for the /health/ endpoint."""

from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient


@override_settings(ROOT_URLCONF="config.urls")
class HealthCheckEndpointTest(TestCase):
    """Verify the health check endpoint returns a minimal liveness signal."""

    def setUp(self):
        self.client = APIClient()
        self.url = "/health/"

    # --- Happy path ---

    def test_get_returns_200(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_response_is_json(self):
        response = self.client.get(self.url)
        self.assertEqual(response["Content-Type"], "application/json")

    def test_response_contains_status_ok(self):
        response = self.client.get(self.url)
        self.assertEqual(response.data, {"status": "ok"})

    # --- Unsupported methods ---

    def test_post_rejected(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_put_rejected(self):
        response = self.client.put(self.url)
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_delete_rejected(self):
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_patch_rejected(self):
        response = self.client.patch(self.url)
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
