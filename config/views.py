"""Project-level views."""

import logging

from django.core.cache import caches
from django.db import connection
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

logger = logging.getLogger(__name__)

_HEALTH_KEY = "__health_check__"


def _check_postgres() -> str:
    """Return 'ok' if PostgreSQL is reachable, 'unavailable' otherwise."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return "ok"
    except Exception:
        logger.exception("Health check: PostgreSQL unavailable")
        return "unavailable"


def _check_redis() -> str:
    """Return 'ok' if Redis is reachable, 'unavailable' otherwise."""
    try:
        cache = caches["default"]
        cache.set(_HEALTH_KEY, "1", 10)
        cache.get(_HEALTH_KEY)
        return "ok"
    except Exception:
        logger.exception("Health check: Redis unavailable")
        return "unavailable"


@api_view(["GET"])
@permission_classes([AllowAny])
def health_check(request):
    """Readiness probe — checks PostgreSQL and Redis availability.

    Returns HTTP 200 when all dependencies are healthy, HTTP 503 otherwise.
    The response body never exposes credentials, connection strings,
    stack traces, or sensitive infrastructure details.
    """
    postgres = _check_postgres()
    redis = _check_redis()

    all_ok = postgres == "ok" and redis == "ok"

    return Response(
        {
            "status": "ok" if all_ok else "degraded",
            "postgres": postgres,
            "redis": redis,
        },
        status=200 if all_ok else 503,
    )
