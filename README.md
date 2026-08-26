# RelayEngine

A multi-provider payment webhook reliability platform supporting **Paystack** and **Flutterwave**.

RelayEngine ensures that payment webhook notifications are received, validated, deduplicated, and reliably processed — even when upstream providers experience delivery failures, retries, or concurrent duplicate sends. It provides durable transaction records with idempotency guarantees, automatic retry with exponential backoff, dead-letter recovery for events that exhaust all retries, and stale-processing recovery for events stuck due to worker failures.

![Python](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)
![Django](https://img.shields.io/badge/Django-5.x-092E20?logo=django&logoColor=white)
![Django REST Framework](https://img.shields.io/badge/DRF-3.x-A30000?logo=django&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)
![Celery](https://img.shields.io/badge/Celery-5.x-37B84F?logo=celery&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)

## Architecture

```mermaid
flowchart TD
    A["Provider<br/>Paystack / Flutterwave"] -->|POST| B["Ingestion Endpoint<br/>/api/v1/webhooks/&lt;provider&gt;/"]
    B -->|1| C{"Body size<br/>check"}
    C -->|oversized| D["413 Payload Too Large"]
    C -->|ok| E{"HMAC signature<br/>verification"}
    E -->|invalid| F["400 Invalid Signature"]
    E -->|valid| G["Parse JSON payload"]
    G --> H{"Idempotency<br/>key exists?"}
    H -->|yes| I["200 Duplicate"]
    H -->|no| J["Persist WebhookEvent<br/>status: RECEIVED"]
    J -->|on_commit| K["Celery Task<br/>process_webhook_event"]
    K --> L["Phase 1: select_for_update<br/>status: PROCESSING"]
    L --> M["Phase 2: Normalize → Dispatch → Handler"]
    M --> N["TransactionRecord created<br/>idempotent"]
    M --> O{"Outcome"}
    O -->|success| P["status: PROCESSED"]
    O -->|retryable error| Q{"Retries<br/>exhausted?"}
    Q -->|no| R["Exponential backoff → retry"]
    Q -->|yes| S["status: DEAD_LETTER"]
    O -->|permanent error| T["status: FAILED"]
    S -->|recover endpoint| U["Reset to RECEIVED → re-queue"]
    L -.->|worker crash| V["Stale recovery command<br/>reset to RECEIVED"]
```

### Processing Flow

1. **Ingestion** — Provider sends a signed webhook to the ingestion endpoint.
2. **Body size check** — Requests exceeding the configurable limit (default 1 MiB) are rejected with `413 Payload Too Large` before any processing occurs.
3. **Signature verification** — The raw request body is verified against the provider's HMAC signature *before* any payload parsing.
4. **Idempotency key** — A deterministic SHA-256 key is generated from `provider|event_type|primary_identifier` and checked against the database unique constraint.
5. **Persist** — The event is stored as a `WebhookEvent` with status `RECEIVED`. Duplicates are caught by the `(provider, idempotency_key)` unique constraint and returned as `200 OK {"status": "duplicate"}`.
6. **Dispatch** — On successful commit, a Celery task is queued via `transaction.on_commit`.
7. **Process** — The Celery task acquires a row lock (`select_for_update`), transitions to `PROCESSING`, normalizes the payload, and dispatches to the provider-specific handler.
8. **Business effect** — The handler creates a `TransactionRecord` (idempotent — duplicate deliveries are silent no-ops).
9. **Complete** — The event transitions to `PROCESSED`, `FAILED`, or `DEAD_LETTER`.

## Supported Providers

### Paystack

| Event Type | Handler | Business Effect |
|---|---|---|
| `charge.success` | `handle_charge_success` | Creates `TransactionRecord` |

**Signature verification:** HMAC SHA-512 of the raw request body, compared against the `x-paystack-signature` header. Key: `PAYSTACK_SECRET_KEY`.

### Flutterwave

| Event Type | Handler | Business Effect |
|---|---|---|
| `charge.completed` | `handle_charge_completed` | Creates `TransactionRecord` |

**Signature verification:** HMAC SHA-256 of the raw request body, base64-encoded and compared against the `flutterwave-signature` header. Key: `FLUTTERWAVE_SECRET_HASH`.

## Reliability Mechanisms

### HMAC Signature Verification

Every incoming webhook is cryptographically verified against the provider's signing secret before any payload parsing occurs. The verification operates on the raw request bytes — no JSON serialization or deserialization intervenes — preventing byte-level canonicalization attacks. Timing-safe comparison (`hmac.compare_digest`) prevents timing side-channel attacks. Missing secrets raise `SignatureConfigurationError` rather than silently rejecting all requests, surfacing misconfiguration immediately.

### Ingestion Idempotency

- **Key generation:** `SHA-256(provider|event_type|primary_identifier)` where `primary_identifier` is `data.id` (or `data.reference` as fallback).
- **Database constraint:** `UNIQUE(provider, idempotency_key)` on `WebhookEvent`.
- **Race condition safety:** Concurrent duplicate ingestion requests hit the `IntegrityError` handler inside `transaction.atomic()` — the first insert wins, the second returns `{"status": "duplicate"}`.

### Business-Side Effect Idempotency

- **Database constraint:** `UNIQUE(provider, provider_event_id)` on `TransactionRecord`.
- **Idempotent handler:** The handler wraps creation in `transaction.atomic()`. If the unique constraint fires (`IntegrityError`), it is caught and treated as a successful no-op — the event still reaches `PROCESSED` status.
- **Concurrent safety:** Two workers processing the same event concurrently will both attempt to create the `TransactionRecord`; the unique constraint ensures exactly one record is created.

### PostgreSQL Transactions

All database operations use `transaction.atomic()` blocks. The ingestion endpoint wraps `WebhookEvent` creation and Celery dispatch in an atomic block, with `IntegrityError` caught for duplicate handling. The processing task uses `select_for_update()` inside an atomic block for the `RECEIVED → PROCESSING` transition, holding the row lock only for the state change before releasing it for the processing phase.

### Concurrency Protection

`select_for_update()` acquires a row-level lock during the `RECEIVED → PROCESSING` transition, preventing multiple Celery workers from processing the same event simultaneously. The lock is held only within a short atomic block (the state transition), not across the processing phase, keeping the locking window minimal.

### Celery Asynchronous Processing

Events are processed asynchronously via Celery with `transaction.on_commit` dispatch, ensuring tasks are only queued after the database transaction commits. Configuration: `CELERY_TASK_ACKS_LATE = True` (tasks acknowledged after execution, preventing loss on worker crash), `CELERY_TASK_REJECT_ON_WORKER_LOST = True` (tasks requeued on worker disconnect), and a database-backed result backend (`django-db`) for durability across Redis restarts.

### Exponential Retry and Backoff

| Configuration | Value |
|---|---|
| `MAX_RETRIES` | 3 |
| `RETRY_BACKOFF_BASE` | 30 seconds |
| Backoff schedule | 30s, 60s, 120s (exponential: base × 2^(attempt-1)) |

- `RetryableWebhookError` — Signals a transient failure. The task retries with exponential backoff.
- Any other exception — Treated as a permanent failure. No retry.

### Dead-Letter Handling and Recovery

| Status | Meaning | Recovery |
|---|---|---|
| `FAILED` | Permanent failure — the event cannot be processed as-is. | Manual investigation required. |
| `DEAD_LETTER` | All retry attempts exhausted. The last error was transient. | Recoverable via the authenticated recovery endpoint. |

Recovery resets the event to `RECEIVED`, clears error fields, and re-queues it for processing.

### Stale PROCESSING Recovery

When a Celery worker crashes after transitioning an event to `PROCESSING` but before completing processing, the event can become permanently stuck. A management command (`recover_stale_events`) detects and recovers these events:

- Identifies `PROCESSING` events where `processing_started_at` exceeds a configurable threshold (default: 10 minutes).
- Uses `select_for_update()` per-event for concurrent safety.
- Re-checks status after acquiring the lock (a fast worker may have finished).
- Resets to `RECEIVED` and dispatches a new Celery task.

```bash
python manage.py recover_stale_events          # run recovery
python manage.py recover_stale_events --dry-run  # report without modifying
python manage.py recover_stale_events --threshold 15  # custom threshold
```

### Redis Distributed Rate Limiting

Ingestion endpoints are protected by a Redis-backed distributed rate limiter (`WebhookIngestionThrottle`). Default: 100 requests/minute per IP. Configurable via the `WEBHOOK_INGESTION_RATE` environment variable. Uses Django's Redis cache backend (DB 1, separate from the Celery broker on DB 0) for shared state across workers.

### Request Body Size Protection

Webhook payloads are limited to a configurable maximum size (default: 1 MiB). Enforcement happens at two levels:

1. **Django middleware** (`CommonMiddleware` via `DATA_UPLOAD_MAX_MEMORY_SIZE`) — rejects before the view runs, using the `Content-Length` header.
2. **Application-level check** in the ingestion view — reads the actual body and rejects with `413 Payload Too Large` if it exceeds the limit.

Both are configured via `WEBHOOK_MAX_BODY_SIZE` (env var).

## Health / Readiness Check

The `/health/` endpoint serves as a readiness probe. It checks:

- **PostgreSQL** — `SELECT 1`
- **Redis** — `SET` + `GET` on a trivial key

Returns `HTTP 200` when all dependencies are healthy, `HTTP 503` when one or more are unavailable. The response body identifies per-dependency status without exposing credentials, connection strings, or stack traces.

```json
{
    "status": "ok",
    "postgres": "ok",
    "redis": "ok"
}
```

## API Endpoints

### Webhook Ingestion

#### Paystack

```
POST /api/v1/webhooks/paystack/
Content-Type: application/json
X-Paystack-Signature: <hex-encoded HMAC SHA-512>

<raw JSON payload>
```

| Response | Status | Body |
|---|---|---|
| Accepted (new event) | `202 Accepted` | `{"status": "accepted", "event_id": "<uuid>"}` |
| Duplicate | `200 OK` | `{"status": "duplicate"}` |
| Invalid signature | `400 Bad Request` | `{"detail": "Invalid signature."}` |
| Malformed JSON | `400 Bad Request` | `{"detail": "Malformed JSON payload."}` |
| Payload too large | `413 Request Entity Too Large` | `{"detail": "Payload too large."}` |
| Misconfiguration | `500 Internal Server Error` | `{"detail": "Internal configuration error."}` |

#### Flutterwave

```
POST /api/v1/webhooks/flutterwave/
Content-Type: application/json
Flutterwave-Signature: <base64-encoded HMAC SHA-256>

<raw JSON payload>
```

Same response formats as Paystack.

### Dead-Letter Recovery

```
POST /api/v1/webhooks/events/<event_id>/recover/
Authorization: Bearer <token>
```

Requires authentication. Resets a `DEAD_LETTER` event to `RECEIVED` and re-queues it for processing.

| Response | Status | Body |
|---|---|---|
| Recovered | `202 Accepted` | `{"status": "recovered", "event_id": "<uuid>", "event_status": "received"}` |
| Event not found | `404 Not Found` | `{"detail": "Event not found."}` |
| Not recoverable | `400 Bad Request` | `{"detail": "Cannot recover event <uuid>: status is '...', expected 'dead_letter'."}` |
| Unauthenticated | `403 Forbidden` | — |

### Health Check

```
GET /health/
```

| Response | Status | Body |
|---|---|---|
| All healthy | `200 OK` | `{"status": "ok", "postgres": "ok", "redis": "ok"}` |
| Degraded | `503 Service Unavailable` | `{"status": "degraded", "postgres": "...", "redis": "..."}` |

## Testing

The test suite contains **360 tests** across 14 test files:

| Test File | Coverage |
|---|---|
| `test_views.py` | Ingestion endpoints, signature enforcement, duplicates, recovery endpoint, task dispatch, rate limiting |
| `test_signature.py` | Provider-specific signature verification, timing-safe comparison, cross-provider isolation |
| `test_tasks.py` | Celery task lifecycle, retry behavior, backoff calculation, dead-letter transitions |
| `test_processing.py` | Processing pipeline, TransactionRecord integration, idempotency, cross-provider independence |
| `test_handlers.py` | Handler dispatch, TransactionRecord creation, concurrent duplicates, idempotent no-ops |
| `test_models.py` | Model constraints, FK behavior, ordering, UUID primary keys |
| `test_idempotency.py` | Key generation, determinism, provider isolation, SHA-256 construction |
| `test_normalization.py` | Paystack and Flutterwave payload normalization, `original_event_id` mapping |
| `test_recovery.py` | Recovery service, field resets, Celery dispatch orchestration |
| `test_negative_paths.py` | Unsupported providers/events, happy-path smoke tests, retry behavior regression |
| `test_stale_recovery.py` | Stale PROCESSING recovery, `processing_started_at` lifecycle, threshold configuration, concurrent recovery safety, idempotency preservation |
| `test_body_size.py` | Oversized payload rejection, boundary behavior, both providers, signature validation preservation |
| `test_health.py` | Dependency-aware readiness check, PostgreSQL/Redis failure simulation, no sensitive info leakage |
| `test_cache.py` | Cache configuration, Redis backend, DB separation from Celery broker |

Run the full suite:

```bash
python manage.py test apps.webhooks --verbosity=2
```

## Project Structure

```
relay_engine/
├── config/
│   ├── __init__.py
│   ├── celery.py              # Celery app configuration
│   ├── settings.py            # Django settings
│   ├── urls.py                # Root URL configuration
│   ├── views.py               # Health/readiness endpoint
│   ├── asgi.py
│   └── wsgi.py
├── apps/
│   └── webhooks/
│       ├── models.py              # WebhookEvent, TransactionRecord
│       ├── views.py               # Ingestion + recovery endpoints
│       ├── urls.py                # API URL patterns
│       ├── tasks.py               # Celery tasks (process_webhook_event)
│       ├── exceptions.py          # Domain exceptions
│       ├── throttling.py          # Redis-backed rate limiter
│       ├── apps.py
│       ├── services/
│       │   ├── signature.py       # Provider signature verification
│       │   ├── idempotency.py     # Idempotency key generation
│       │   ├── normalization.py   # Provider → NormalizedWebhookEvent
│       │   ├── processing.py      # Business logic orchestration
│       │   ├── recovery.py        # Dead-letter recovery service
│       │   └── handlers/
│       │       ├── registry.py    # Handler dispatch registry
│       │       ├── __init__.py
│       │       ├── paystack.py    # Paystack charge.success handler
│       │       └── flutterwave.py # Flutterwave charge.completed handler
│       ├── management/
│       │   └── commands/
│       │       └── recover_stale_events.py  # Stale PROCESSING recovery
│       ├── migrations/
│       │   ├── 0001_initial.py
│       │   ├── 0002_add_retry_and_dead_letter.py
│       │   ├── 0003_add_transaction_record.py
│       │   └── 0004_add_processing_started_at.py
│       └── tests/
│           ├── __init__.py
│           ├── test_views.py
│           ├── test_signature.py
│           ├── test_tasks.py
│           ├── test_processing.py
│           ├── test_handlers.py
│           ├── test_models.py
│           ├── test_idempotency.py
│           ├── test_normalization.py
│           ├── test_recovery.py
│           ├── test_negative_paths.py
│           ├── test_stale_recovery.py
│           ├── test_body_size.py
│           ├── test_health.py
│           └── test_cache.py
├── docker-compose.yml
├── manage.py
├── requirements.txt
├── .env.example
└── README.md
```

## Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `DJANGO_SECRET_KEY` | Yes (production) | `django-insecure-change-me-in-production` | Django secret key |
| `DJANGO_DEBUG` | No | `False` | Enable debug mode |
| `DJANGO_ALLOWED_HOSTS` | No | `localhost,127.0.0.1` | Comma-separated allowed hosts |
| `POSTGRES_DB` | No | `relayengine` | PostgreSQL database name |
| `POSTGRES_USER` | No | `relayengine` | PostgreSQL user |
| `POSTGRES_PASSWORD` | No | `relayengine_dev` | PostgreSQL password |
| `POSTGRES_HOST` | No | `localhost` | PostgreSQL host |
| `POSTGRES_PORT` | No | `5432` | PostgreSQL port |
| `REDIS_CACHE_URL` | No | `redis://localhost:6379/1` | Redis cache URL (DB 1) |
| `CELERY_BROKER_URL` | No | `redis://localhost:6379/0` | Celery broker URL (DB 0) |
| `CELERY_RESULT_BACKEND` | No | `django-db` | Celery result backend |
| `PAYSTACK_SECRET_KEY` | Yes | — | Paystack webhook signing secret |
| `FLUTTERWAVE_SECRET_HASH` | Yes | — | Flutterwave webhook signing secret |
| `WEBHOOK_INGESTION_RATE` | No | `100/minute` | Rate limit for ingestion endpoints |
| `WEBHOOK_MAX_BODY_SIZE` | No | `1048576` (1 MiB) | Maximum webhook payload size in bytes |
| `STALE_PROCESSING_THRESHOLD_MINUTES` | No | `10` | Minutes before a PROCESSING event is considered stale |

## Getting Started

### 1. Start PostgreSQL and Redis

```bash
docker compose up -d postgres redis
```

### 2. Set up the Python environment

```bash
python -m venv .venv
source .venv/Scripts/activate  # Windows
pip install -r requirements.txt
```

### 3. Configure environment

```bash
cp .env.example .env
# Edit .env with your database credentials and provider secrets
```

### 4. Run migrations

```bash
python manage.py migrate
```

### 5. Create a Django superuser (for recovery endpoint authentication)

```bash
python manage.py createsuperuser
```

### 6. Run the Django development server

```bash
python manage.py runserver
```

### 7. Start the Celery worker

```bash
celery -A config worker --loglevel=info
```

### 8. Run the test suite

```bash
python manage.py test apps.webhooks --verbosity=2
```

## Known Limitations

- **No admin registration** — `WebhookEvent` and `TransactionRecord` are not registered in Django admin.
- **No structured logging** — Logs use plain text rather than structured JSON, which limits log aggregation options.
- **No payload archival** — Full webhook payloads are stored in the `payload` JSON field indefinitely and could grow unbounded over time.
- **No metrics/monitoring** — No Prometheus or StatsD integration for operational observability.
- **No database connection pooling** — No pgbouncer or connection pool configured; relies on Django's default connection handling.
