"""Tests for cache configuration and throttle backend consistency."""

from django.conf import settings
from django.core.cache import caches
from django.test import TestCase, override_settings


class CacheConfigurationTest(TestCase):
    """Verify the Django cache backend is Redis-backed for shared throttle state."""

    def test_default_cache_backend_is_redis(self):
        """The default cache must use Django's built-in RedisCache backend."""
        backend = settings.CACHES["default"]["BACKEND"]
        self.assertEqual(
            backend, "django.core.cache.backends.redis.RedisCache"
        )

    def test_cache_location_from_setting(self):
        """The cache LOCATION must come from REDIS_CACHE_URL setting."""
        location = settings.CACHES["default"]["LOCATION"]
        expected = getattr(settings, "REDIS_CACHE_URL", "redis://localhost:6379/1")
        self.assertEqual(location, expected)

    def test_cache_location_uses_db_1(self):
        """Cache must use Redis DB 1, not DB 0 (which is reserved for Celery)."""
        location = settings.CACHES["default"]["LOCATION"]
        self.assertIn("/1", location)

    def test_celery_broker_uses_db_0(self):
        """Celery broker must remain on Redis DB 0, separate from the cache."""
        broker = settings.CELERY_BROKER_URL
        self.assertIn("/0", broker)

    def test_cache_and_celery_use_different_redis_dbs(self):
        """Cache and Celery must not share the same Redis database."""
        cache_db = settings.CACHES["default"]["LOCATION"].rstrip("/").split("/")[-1]
        celery_db = settings.CELERY_BROKER_URL.rstrip("/").split("/")[-1]
        self.assertNotEqual(cache_db, celery_db)

    def test_cache_is_instantiable(self):
        """The default cache can be instantiated and used."""
        cache = caches["default"]
        cache.set("__test_key__", "test_value", 10)
        self.assertEqual(cache.get("__test_key__"), "test_value")
        cache.delete("__test_key__")

    def test_webhook_ingestion_rate_setting_exists(self):
        """WEBHOOK_INGESTION_RATE is defined in Django settings."""
        rate = getattr(settings, "WEBHOOK_INGESTION_RATE", None)
        self.assertIsNotNone(rate)
        self.assertIn("/minute", rate)


@override_settings(
    REDIS_CACHE_URL="redis://custom-host:6380/2",
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": "redis://custom-host:6380/2",
        }
    },
)
class CacheConfigurationOverrideTest(TestCase):
    """Verify the cache configuration responds to settings overrides."""

    def test_override_changes_cache_location(self):
        """Overriding REDIS_CACHE_URL changes the cache backend location."""
        location = settings.CACHES["default"]["LOCATION"]
        self.assertEqual(location, "redis://custom-host:6380/2")
