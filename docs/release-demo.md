# Release demo and recovery

The demo uses synthetic accounts and a fresh Docker Compose project. It runs
PostgreSQL, the API, separate Redis instances for caching and job delivery, a
Linux Celery worker, and Mailpit. The project name and database ports are
assigned per run. The built image is available for subsequent runs.

## Run the demo

From the repository root with Python 3.12 and Docker Desktop running:

```powershell
python -m pip install -r requirements-dev.txt
python -m scripts.release_demo
```

The script uses `.env.example` and supplies fresh credentials for its own
stack. It removes that project's containers and volumes after the run and
writes `summary.json` and the downloadable invoice in
`.orderly-data/release/<run>/`. The first build may need to download images and
Python packages.

## Walkthrough

1. An administrator creates a ₹199.50 product and puts five units in stock.
   Two public detail requests show a Redis cache hit in the metrics.
2. A customer orders two units. Both requests with the same idempotency key
   return the same order. A separate customer receives HTTP 404 for that
   order. A customer also receives HTTP 403 from the admin order list.
3. Checkout reuses the same session. Two deliveries of one signed simulator
   event return HTTP 202. One event is reconciled, two units are consumed, and
   the order is paid for ₹399.00.
4. The worker produces one invoice and one Mailpit confirmation. An
   administrator fulfills the paid order. Repeating fulfillment returns the
   same status.
5. A PostgreSQL backup is restored to a separate database in the disposable
   stack. The script compares order state, stock, the payment ledger, both job
   outcomes, and invoice metadata before and after restoration.

For a manual walkthrough, use the normal app setup in the
[README](../README.md). Open Swagger and Mailpit from the same local stack. To
create an administrator locally, run
`python -m app.bootstrap_admin admin@example.com`. Set distinct
`AUTH_JWT_SECRET` and `PAYMENT_WEBHOOK_SECRET` values in your local `.env`
before testing login and simulated payment. Use a fresh value from
`python -c "import secrets; print(secrets.token_hex(32))"` for each setting.

## Recovery and rollout

The demo verifies `pg_dump` and `pg_restore` on a fresh target database. The
database dump contains invoice metadata. The separately stored PDF needs its
own file backup. A recovery run should compare the invoice record and the PDF
before reopening the invoice endpoint.
[PostgreSQL backup documentation](https://www.postgresql.org/docs/17/app-pgdump.html)

Release CI runs linting, database tests, migrations, and a local image build.
Keep the previous image tag and record the applied Alembic revision before
deploying. To roll back the app, use the previous image only after checking
that it supports the applied schema. For an incompatible migration, rehearse
a forward fix or restore into a fresh database before switching traffic.

For a failed outbox job, use the inspection and replay commands in the
[README](../README.md). Confirm the result in Mailpit or through the invoice
endpoint. SMTP delivery can be ambiguous after a worker crash, so check the
inbox before replaying a confirmation.

## Portfolio evidence

- Placed and fulfilled INR orders with PostgreSQL inventory reservations and
  idempotent order and payment requests.
- Generated customer-only PDF invoices and queued confirmations using a
  PostgreSQL outbox, Redis, and Celery.
- Measured a local median trial p95 change from 160 ms uncached to 140 ms with
  warm Redis at about 52 requests per second. See the
  [benchmark setup and results](../benchmarks/RESULTS.md).
