# RelayEngine

A multi-provider payment webhook reliability platform supporting **Paystack** and **Flutterwave**.

RelayEngine ensures that payment webhook notifications are received, validated, deduplicated, and reliably processed — even when upstream providers experience delivery failures, retries, or concurrent duplicate sends. It provides durable transaction records with idempotency guarantees, automatic retry with exponential backoff, and dead-letter recovery for events that exhaust all retries.

## Architecture

```
Provider (Paystack/Flutterwave)
    │
    ▼
POST /api/v1/webhooks/<provider>/     ◄── Signature verification
    │                                     Idempotency dedup
    ▼                                     Raw payload storage
WebhookEvent (status: RECEIVED)
    │
    │  transaction.on_commit → Celery task
    ▼
process_webhook_event (Celery task)
    │
    ├── Phase 1: select_for_update → status: PROCESSING
    │
    └── Phase 2: Normalize → Dispatch → Handler
            │
            ├── TransactionRecord created (idempotent)
            └── status: PROCESSED | FAILED | DEAD_LETTER
```

### Processing Flow

1. **Ingestion** — Provider sends a signed webhook to the ingestion endpoint.
2. **Signature verification** — The raw request body is verified against the provider's HMAC signature *before* any payload parsing.
3. **Idempotency key** — A deterministic SHA-256 key is generated from `provider|event_type|primary_identifier` and checked against the database unique constraint.
4. **Persist** — The event is stored as a `WebhookEvent` with status `RECEIVED`. Duplicates are caught by the `(provider, idempotency_key)` unique constraint and returned as `200 OK {"status": "duplicate"}`.
5. **Dispatch** — On successful commit, a Celery task is queued via `transaction.on_commit`.
6. **Process** — The Celery task acquires a row lock (`select_for_update`), transitions to `PROCESSING`, normalizes the payload, and dispatches to the provider-specific handler.
7. **Business effect** — The handler creates a `TransactionRecord` (idempotent — duplicate deliveries are silent no-ops).
8. **Complete** — The event transitions to `PROCESSED`, `FAILED`, or `DEAD_LETTER`.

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

## Idempotency Guarantees

RelayEngine provides idempotency at two levels:

### Webhook Ingestion

- **Key generation:** `SHA-256(provider|event_type|primary_identifier)` where `primary_identifier` is `data.id` (or `data.reference` as fallback).
- **Database constraint:** `UNIQUE(provider, idempotency_key)` on `WebhookEvent`.
- **Race condition safety:** Concurrent duplicate ingestion requests hit the `IntegrityError` handler inside `transaction.atomic()` — the first insert wins, the second returns `{"status": "duplicate"}`.

### Business-Side Effects (TransactionRecord)

- **Database constraint:** `UNIQUE(provider, provider_event_id)` on `TransactionRecord`.
- **Idempotent handler:** The handler wraps creation in `transaction.atomic()`. If the unique constraint fires (`IntegrityError`), it is caught and treated as a successful no-op — the event still reaches `PROCESSED` status.
- **Concurrent safety:** Two workers processing the same event concurrently will both attempt to create the `TransactionRecord`; the unique constraint ensures exactly one record is created.

## TransactionRecord

A minimal, durable model capturing the business result of a successfully processed transaction.

| Field | Description |
|---|---|
| `id` | UUID primary key |
| `webhook_event` | FK to the originating `WebhookEvent` (PROTECT on delete) |
| `provider` | `paystack` or `flutterwave` |
| `provider_event_id` | Provider's unique transaction/charge identifier |
| `reference` | Payment reference (if available) |
| `amount` | Amount in smallest currency unit |
| `currency` | ISO 4217 currency code |
| `created_at` | When the record was created |

The unique constraint on `(provider, provider_event_id)` is the final safety net preventing duplicate business effects.

## Celery Retry Behavior

The Celery task `process_webhook_event` handles retries with exponential backoff:

| Configuration | Value |
|---|---|
| `MAX_RETRIES` | 3 |
| `RETRY_BACKOFF_BASE` | 30 seconds |
| Backoff schedule | 30s, 60s, 120s (exponential: base × 2^(attempt-1)) |

### Retry Triggers

- `RetryableWebhookError` — Signals a transient failure (e.g., network timeout, temporary external service unavailability). The task retries with exponential backoff.
- Any other exception — Treated as a permanent failure. No retry.

### FAILED vs DEAD_LETTER

| Status | Meaning | Recovery |
|---|---|---|
| `FAILED` | Permanent failure — the event cannot be processed as-is. | Manual investigation required. Cannot be recovered via the API. |
| `DEAD_LETTER` | All retry attempts exhausted. The last error was transient. | Can be recovered via the recovery endpoint to re-enter the processing pipeline. |

## Dead-Letter Recovery

Recovery is available via the authenticated recovery endpoint:

```
POST /api/v1/webhooks/events/<event_id>/recover/
```

### Requirements

- **Authentication required** — The endpoint uses Django REST Framework's `IsAuthenticated` permission class. Unauthenticated requests receive `403 Forbidden`.
- **Event must be in `DEAD_LETTER` status** — Any other status returns `400 Bad Request`.

### What Recovery Does

1. Validates the event is in `DEAD_LETTER` state.
2. Resets the event fields:
   - `status` → `received`
   - `retry_count` → `0`
   - `error_message` → `None`
   - `failed_at` → `None`
   - `processed_at` → `None`
3. Queues the event for re-processing via the Celery task.

Recovery does not directly process the event — it only resets state and dispatches.

## Project Structure

```
relay_engine/
├── config/
│   ├── __init__.py
│   ├── celery.py              # Celery app configuration
│   ├── settings.py            # Django settings
│   ├── urls.py                # Root URL configuration
│   ├── asgi.py
│   └── wsgi.py
├── apps/
│   └── webhooks/
│       ├── models.py          # WebhookEvent, TransactionRecord
│       ├── views.py           # Ingestion + recovery endpoints
│       ├── urls.py            # API URL patterns
│       ├── tasks.py           # Celery tasks (process_webhook_event)
│       ├── exceptions.py      # Domain exceptions
│       ├── services/
│       │   ├── signature.py       # Provider signature verification
│       │   ├── idempotency.py     # Idempotency key generation
│       │   ├── normalization.py   # Provider → NormalizedWebhookEvent
│       │   ├── processing.py      # Business logic orchestration
│       │   ├── recovery.py        # Dead-letter recovery service
│       │   └── handlers/
│       │       ├── registry.py    # Handler dispatch registry
│       │       ├── paystack.py    # Paystack charge.success handler
│       │       └── flutterwave.py # Flutterwave charge.completed handler
│       ├── migrations/
│       │   ├── 0001_initial.py
│       │   ├── 0002_add_retry_and_dead_letter.py
│       │   └── 0003_add_transaction_record.py
│       └── tests/
│           ├── test_views.py
│           ├── test_signature.py
│           ├── test_tasks.py
│           ├── test_processing.py
│           ├── test_handlers.py
│           ├── test_models.py
│           ├── test_idempotency.py
│           ├── test_normalization.py
│           ├── test_recovery.py
│           └── test_negative_paths.py
├── docker-compose.yml
├── manage.py
├── requirements.txt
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
| `CELERY_BROKER_URL` | No | `redis://localhost:6379/0` | Celery broker URL |
| `CELERY_RESULT_BACKEND` | No | `django-db` | Celery result backend |
| `PAYSTACK_SECRET_KEY` | Yes | — | Paystack webhook signing secret |
| `FLUTTERWAVE_SECRET_HASH` | Yes | — | Flutterwave webhook signing secret |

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

## API Endpoints

### Webhook Ingestion

#### Paystack

```
POST /api/v1/webhooks/paystack/
Content-Type: application/json
X-Paystack-Signature: <hex-encoded HMAC SHA-512>

<raw JSON payload>
```

**Success (new event):**
```http
HTTP/1.1 202 Accepted
{
    "status": "accepted",
    "event_id": "550e8400-e29b-41d4-a716-446655440000"
}
```

**Duplicate:**
```http
HTTP/1.1 200 OK
{
    "status": "duplicate"
}
```

**Invalid signature:**
```http
HTTP/1.1 400 Bad Request
{
    "detail": "Invalid signature."
}
```

**Malformed JSON:**
```http
HTTP/1.1 400 Bad Request
{
    "detail": "Malformed JSON payload."
}
```

**Missing event type:**
```http
HTTP/1.1 400 Bad Request
{
    "detail": "Missing event type in payload."
}
```

**Missing provider secret (misconfiguration):**
```http
HTTP/1.1 500 Internal Server Error
{
    "detail": "Internal configuration error."
}
```

#### Flutterwave

```
POST /api/v1/webhooks/flutterwave/
Content-Type: application/json
Flutterwave-Signature: <base64-encoded HMAC SHA-256>

<raw JSON payload>
```

Same response formats as Paystack. Uses the `flutterwave-signature` header and `FLUTTERWAVE_SECRET_HASH` secret.

### Dead-Letter Recovery

```
POST /api/v1/webhooks/events/<event_id>/recover/
Authorization: Bearer <token>
```

**Requires authentication.** The endpoint uses Django REST Framework's `IsAuthenticated` permission.

**Success:**
```http
HTTP/1.1 202 Accepted
{
    "status": "recovered",
    "event_id": "550e8400-e29b-41d4-a716-446655440000",
    "event_status": "received"
}
```

**Event not found:**
```http
HTTP/1.1 404 Not Found
{
    "detail": "Event not found."
}
```

**Event not recoverable (not DEAD_LETTER):**
```http
HTTP/1.1 400 Bad Request
{
    "detail": "Cannot recover event <uuid>: status is 'processed', expected 'dead_letter'."
}
```

**Unauthenticated:**
```http
HTTP/1.1 403 Forbidden
```

## Test Suite

**286 tests** covering:

| Test File | Coverage |
|---|---|
| `test_views.py` | Ingestion endpoints, signature enforcement, duplicates, recovery endpoint, task dispatch |
| `test_signature.py` | Provider-specific signature verification, timing-safe comparison, cross-provider isolation |
| `test_tasks.py` | Celery task lifecycle, retry behavior, backoff calculation, dead-letter transitions |
| `test_processing.py` | Processing pipeline, TransactionRecord integration, idempotency, cross-provider independence |
| `test_handlers.py` | Handler dispatch, TransactionRecord creation, concurrent duplicates, idempotent no-ops |
| `test_models.py` | Model constraints, FK behavior, ordering, UUID primary keys |
| `test_idempotency.py` | Key generation, determinism, provider isolation, SHA-256 construction |
| `test_normalization.py` | Paystack and Flutterwave payload normalization, `original_event_id` mapping |
| `test_recovery.py` | Recovery service, field resets, Celery dispatch orchestration |
| `test_negative_paths.py` | Unsupported providers/events, happy-path smoke tests, retry behavior regression |

Run the full suite:

```bash
python manage.py test apps.webhooks --verbosity=2
```

## Docker Infrastructure

The `docker-compose.yml` provides:

| Service | Image | Port | Purpose |
|---|---|---|---|
| `postgres` | `postgres:16` | 5432 | Primary database |
| `redis` | `redis:7-alpine` | 6379 | Celery broker |

```bash
# Start infrastructure
docker compose up -d

# View logs
docker compose logs -f

# Stop
docker compose down
```

## Known Deferred Improvements

The following items are identified as important but deferred for a future iteration:

- **Request body size limit** — No `DATA_UPLOAD_MAX_MEMORY_SIZE` configured; large payloads could exhaust memory.
- **Structured logging** — Currently plain text; structured JSON logging would improve log aggregation.
- **Payload redaction in logs** — Handlers log transaction details at INFO level; PII could be present in logs.
- **Redis persistence** — Docker Redis uses default config without RDB/AOF persistence enabled.
- **Database connection pooling** — No `pgbouncer` or connection pool configured.
- **Rate limiting** — No rate limiting on ingestion endpoints.
- **Admin registration** — No `admin.py` registered for `WebhookEvent` or `TransactionRecord`.
- **Health check endpoint** — No `/health` or `/ready` endpoint for load balancer probes.
- **Metrics/monitoring** — No Prometheus or StatsD integration.
- **Webhook payload archival** — Full payloads stored indefinitely; could grow unbounded.
