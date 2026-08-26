"""Tests for the /health/ readiness endpoint.

Verifies that the health check correctly reports PostgreSQL and Redis
availability and returns appropriate HTTP status codes.
"""

from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient


@override_settings(ROOT_URLCONF="config.urls")
class HealthCheckAllHealthyTest(TestCase):
    """Verify the health endpoint when all dependencies are available."""

    def setUp(self):
        self.client = APIClient()
        self.url = "/health/"

    def test_get_returns_200(self):
        """All dependencies healthy → HTTP 200."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_response_is_json(self):
        response = self.client.get(self.url)
        self.assertEqual(response["Content-Type"], "application/json")

    def test_response_structure(self):
        """Response contains status, postgres, and redis keys."""
        response = self.client.get(self.url)
        self.assertEqual(response.data["status"], "ok")
        self.assertEqual(response.data["postgres"], "ok")
        self.assertEqual(response.data["redis"], "ok")

    def test_response_has_all_three_keys(self):
        """No extra or missing keys in the response."""
        response = self.client.get(self.url)
        self.assertEqual(set(response.data.keys()), {"status", "postgres", "redis"})


# ---------------------------------------------------------------------------
# PostgreSQL unavailable
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF="config.urls")
class HealthCheckPostgresDownTest(TestCase):
    """Verify behavior when PostgreSQL is unreachable."""

    def setUp(self):
        self.client = APIClient()
        self.url = "/health/"

    @patch("config.views.connection")
    def test_postgres_unavailable_returns_503(self, mock_connection):
        """PostgreSQL failure → HTTP 503."""
        mock_connection.cursor.side_effect = Exception("connection refused")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    @patch("config.views.connection")
    def test_postgres_unavailable_response_structure(self, mock_connection):
        """Response correctly reports postgres as unavailable."""
        mock_connection.cursor.side_effect = Exception("connection refused")
        response = self.client.get(self.url)
        self.assertEqual(response.data["status"], "degraded")
        self.assertEqual(response.data["postgres"], "unavailable")
        self.assertEqual(response.data["redis"], "ok")


# ---------------------------------------------------------------------------
# Redis unavailable
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF="config.urls")
class HealthCheckRedisDownTest(TestCase):
    """Verify behavior when Redis is unreachable."""

    def setUp(self):
        self.client = APIClient()
        self.url = "/health/"

    @patch("config.views.caches")
    def test_redis_unavailable_returns_503(self, mock_caches):
        """Redis failure → HTTP 503."""
        mock_cache = mock_caches.__getitem__.return_value
        mock_cache.set.side_effect = Exception("Connection refused")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    @patch("config.views.caches")
    def test_redis_unavailable_response_structure(self, mock_caches):
        """Response correctly reports redis as unavailable."""
        mock_cache = mock_caches.__getitem__.return_value
        mock_cache.set.side_effect = Exception("Connection refused")
        response = self.client.get(self.url)
        self.assertEqual(response.data["status"], "degraded")
        self.assertEqual(response.data["postgres"], "ok")
        self.assertEqual(response.data["redis"], "unavailable")


# ---------------------------------------------------------------------------
# Both unavailable
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF="config.urls")
class HealthCheckBothDownTest(TestCase):
    """Verify behavior when both PostgreSQL and Redis are unreachable."""

    def setUp(self):
        self.client = APIClient()
        self.url = "/health/"

    @patch("config.views.caches")
    @patch("config.views.connection")
    def test_both_unavailable_returns_503(self, mock_connection, mock_caches):
        """Both down → HTTP 503."""
        mock_connection.cursor.side_effect = Exception("db down")
        mock_cache = mock_caches.__getitem__.return_value
        mock_cache.set.side_effect = Exception("redis down")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    @patch("config.views.caches")
    @patch("config.views.connection")
    def test_both_unavailable_response_structure(self, mock_connection, mock_caches):
        """Both dependencies reported as unavailable."""
        mock_connection.cursor.side_effect = Exception("db down")
        mock_cache = mock_caches.__getitem__.return_value
        mock_cache.set.side_effect = Exception("redis down")
        response = self.client.get(self.url)
        self.assertEqual(response.data["status"], "degraded")
        self.assertEqual(response.data["postgres"], "unavailable")
        self.assertEqual(response.data["redis"], "unavailable")


# ---------------------------------------------------------------------------
# No sensitive information leaked
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF="config.urls")
class HealthCheckSecurityTest(TestCase):
    """Ensure the health endpoint never leaks sensitive information."""

    def setUp(self):
        self.client = APIClient()
        self.url = "/health/"

    @patch("config.views.connection")
    def test_exception_message_not_in_response(self, mock_connection):
        """Error details from exceptions are not exposed to the client."""
        mock_connection.cursor.side_effect = Exception(
            "FATAL: password authentication failed for user 'relayengine'"
        )
        response = self.client.get(self.url)
        response_str = str(response.data)
        self.assertNotIn("password", response_str.lower())
        self.assertNotIn("relayengine", response_str.lower())
        self.assertNotIn("authentication failed", response_str.lower())

    @patch("config.views.caches")
    def test_redis_exception_not_in_response(self, mock_caches):
        """Redis error details are not exposed to the client."""
        mock_cache = mock_caches.__getitem__.return_value
        mock_cache.set.side_effect = Exception(
            "Error 111 connecting to localhost:6379. Connection refused."
        )
        response = self.client.get(self.url)
        response_str = str(response.data)
        self.assertNotIn("localhost:6379", response_str)
        self.assertNotIn("Connection refused", response_str)

    @patch("config.views.caches")
    @patch("config.views.connection")
    def test_no_connection_strings_leaked(self, mock_connection, mock_caches):
        """Connection strings never appear in the response body."""
        mock_connection.cursor.side_effect = Exception("fail")
        mock_cache = mock_caches.__getitem__.return_value
        mock_cache.set.side_effect = Exception("fail")
        response = self.client.get(self.url)
        response_str = str(response.data)
        self.assertNotIn("redis://", response_str)
        self.assertNotIn("postgres://", response_str)
        self.assertNotIn("postgresql://", response_str)


# ---------------------------------------------------------------------------
# HTTP method restrictions
# ---------------------------------------------------------------------------


@override_settings(ROOT_URLCONF="config.urls")
class HealthCheckMethodTest(TestCase):
    """Verify that only GET is allowed on the health endpoint."""

    def setUp(self):
        self.client = APIClient()
        self.url = "/health/"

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
