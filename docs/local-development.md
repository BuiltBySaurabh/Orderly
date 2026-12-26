# Local development

## Windows setup

Install Python 3.12, VS Code, Git, and Docker Compose. Start Docker Desktop
and open the repository in VS Code.

```powershell
py -3.12 -m venv .venv
Copy-Item .env.example .env
```

Create `.env` once. Choose a local `POSTGRES_PASSWORD`. For the authentication
and payment flows, generate two distinct secrets and put one in
`AUTH_JWT_SECRET` and the other in `PAYMENT_WEBHOOK_SECRET`.

```powershell
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
```

Select `.venv` as the Python interpreter in VS Code and open a new terminal
with the environment active. On Windows you can also call
`.\.venv\Scripts\python.exe` directly. With a Linux or macOS Python 3.12
environment active, use the same `python` and `docker compose` commands below.

```powershell
python -m pip install -r requirements-dev.txt
docker compose up -d postgres
python -m alembic upgrade head
python -m uvicorn app.main:app --reload
```

Open [Swagger UI](http://127.0.0.1:8000/docs). Use
[`/health/live`](http://127.0.0.1:8000/health/live) for process health and
[`/health/ready`](http://127.0.0.1:8000/health/ready) for database readiness.
The [API guide](api.md) walks through login, catalog setup, and checkout.

## Checks

With PostgreSQL running, use a second terminal in the activated environment:

```powershell
python -m ruff check .
python -m pytest -q
python -m alembic check
git diff --check
```

The integration tests use temporary schemas. The backup and restore rehearsal
uses an isolated Compose project through `python -m scripts.release_demo`.

## Background jobs

Apply migrations before starting the workers. Create the invoice directory so
the Windows API and Linux worker can share it.

```powershell
New-Item -ItemType Directory -Path '.orderly-data/invoices' -Force
docker compose --profile jobs up -d --build
```

After processing a simulated payment, get the invoice from
`GET /v1/orders/{order_id}/invoice` as the order owner and look for the
confirmation in [Mailpit](http://127.0.0.1:8025). The invoice returns HTTP 202
while it is being generated.

For a paid order created before job support, enqueue its jobs explicitly.

```powershell
docker compose exec -T jobs-dispatcher python -m app.job_runtime enqueue-paid $orderId
```

Inspect failures before replaying them. An SMTP server can accept an email
before a worker records completion, so check Mailpit before replaying a
confirmation.

```powershell
docker compose exec -T postgres psql -U orderly -d orderly -c "SELECT id, order_id, kind, status, attempts, last_error FROM outbox_jobs WHERE status = 'failed';"
docker compose exec -T jobs-dispatcher python -m app.job_runtime replay $jobId
```

## Cache and benchmark

Set `CATALOG_CACHE_ENABLED=true` in `.env` and restart the VS Code API to use
Redis for public product detail reads. The cache expires after 60 seconds by
default, and a failed invalidation or in-flight fill can leave a stale detail
until that entry expires. Order placement reads current stock and prices
from PostgreSQL.

```powershell
docker compose --profile performance up -d postgres catalog-cache
python -m alembic upgrade head
python -m benchmarks.catalog --trials 3 --seconds 25 --users 20 --rps 50
```

The runner compares disabled, initially cold, and pre-warmed cache modes on the
same 24 products. It saves CSVs and reports under `.orderly-data/benchmarks/`.
Compare achieved throughput, error rates, and database lookups alongside
latency. [Recorded benchmark results](../benchmarks/RESULTS.md)

## Monitoring and shutdown

```powershell
docker compose --profile performance up -d --build
```

Read a product detail repeatedly in the [observed API](http://127.0.0.1:18000/docs)
and open [Grafana](http://127.0.0.1:13000/d/orderly-local/orderly-local-operations).
[Prometheus](http://127.0.0.1:19090) scrapes that API. The benchmark uses separate
processes and writes its own measurements.

The API logs request IDs, normalized routes, response statuses, and latency.
Use the request ID to correlate a local error with its log entry.

To pause, stop Uvicorn and any foreground processes, then stop Orderly's
containers. The named PostgreSQL and Mailpit volumes preserve their data.

```powershell
docker compose --profile jobs --profile performance stop
docker compose --profile jobs --profile performance ps -a
```
