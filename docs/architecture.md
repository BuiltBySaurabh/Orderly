# Architecture

Orderly runs as a modular FastAPI application with PostgreSQL as the source of
truth. The local deployment uses a Redis cache for public product details and a
separate Redis broker for Celery.

```mermaid
flowchart LR
    Client["Swagger or API client"] --> API["FastAPI"]
    API --> PG[("PostgreSQL")]
    API --> Cache[("Redis catalog cache")]
    Simulator["Local payment simulator"] -->|"Signed event"| API
    Processor["Payment processor"] -->|"Reconcile event and enqueue jobs"| PG
    Dispatcher["Outbox dispatcher"] --> PG
    Dispatcher --> Broker[("Redis broker")]
    Broker --> Worker["Celery worker"]
    Worker --> PG
    Worker --> PDF["Private invoice files"]
    Worker --> Mailpit["Mailpit inbox"]
    API -->|"Authorized invoice download"| PDF
    Prometheus -->|"Scrape metrics"| API
    Grafana --> Prometheus
```

## Accounts and access

Customers manage their own orders, checkout sessions, and invoices.
Administrators manage products and stock, inspect orders, and fulfill paid
orders. Protected requests validate the access token and load the account's
current role and active status from PostgreSQL. Public catalog details exclude
inventory counts.

## Order and payment lifecycle

The API claims a customer-scoped idempotency key and locks the requested
product rows in a consistent order. It calculates totals in integer paise,
stores price snapshots, and reserves stock in the same transaction. An
identical retry returns the original response.

A signed simulator event is recorded in a durable inbox. The payment processor
reconciles the expected amount and payment state, consumes the reserved stock,
and queues the invoice and confirmation together. Cancelled and expired
reservations release stock after the simulator checks. Administrators can
fulfill orders after payment succeeds.

## Delivery and recovery

The dispatcher leases outbox jobs and sends them to Celery. A worker with a
current lease generates the PDF or submits a confirmation to Mailpit. Unfinished
jobs can be dispatched again after a lease expires. Invoice retries converge
on one record and storage key. SMTP delivery can be ambiguous around a worker
crash, so check the inbox before replaying a failed confirmation.

The [release demo](release-demo.md) tests order replay, authorization, and
PostgreSQL restoration in a temporary Compose project. The
[AWS assessment](deployment-assessment.md) describes a possible hosted topology
and its cost gate.
