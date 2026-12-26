# Orderly

Orderly is a FastAPI and PostgreSQL demo for INR ordering, inventory
reservations, and simulated payments. The local stack also runs background
invoice and email jobs, Redis catalog caching, and a Grafana dashboard.

```powershell
python -m scripts.release_demo
```

Run the demo from an installed Python 3.12 virtual environment with Docker
Desktop running. It creates a disposable Compose project, walks through a
paid order and its replay, and verifies a PostgreSQL restore. It saves the
results under `.orderly-data/release/`.

- [Demo walkthrough and recovery](docs/release-demo.md)
- [Catalog benchmark results](benchmarks/RESULTS.md)
- [AWS assessment and cost boundary](docs/deployment-assessment.md)

## Local setup

Install Python 3.12 and Docker Compose. Open the project in VS Code and
run the following from PowerShell:

```powershell
py -3.12 -m venv .venv
Copy-Item .env.example .env
```

Select `.venv` as the Python interpreter in VS Code. Set a local
`POSTGRES_PASSWORD` in `.env` before starting PostgreSQL for the first
time. Open a new terminal with the virtual environment active.

```powershell
python -m pip install -r requirements-dev.txt
docker compose up -d postgres
python -m alembic upgrade head
python -m uvicorn app.main:app --reload
```

The API docs are at `http://127.0.0.1:8000/docs`. Use `/health/live`
to check the API process and `/health/ready` to check database access.

```powershell
python -m ruff check .
python -m pytest -q
```

## Invoices and confirmation emails

Apply migrations with PostgreSQL running, then start the optional jobs stack.
Create the invoice directory before starting the worker so it is shared with
the API running in VS Code.

```powershell
New-Item -ItemType Directory -Path '.orderly-data/invoices' -Force
docker compose --profile jobs up -d --build
```

After a simulated payment is processed, the worker generates the PDF and sends
a confirmation into Mailpit at http://127.0.0.1:8025. While logged in as the
customer, use `GET /v1/orders/{order_id}/invoice` for the PDF. The endpoint
returns HTTP 202 while the invoice is pending.

For a paid order created before job support was added, queue its jobs explicitly:

```powershell
docker compose exec -T jobs-dispatcher python -m app.job_runtime enqueue-paid $orderId
```

Inspect failed jobs before replaying them. An SMTP server might have accepted an
email before a worker crashed, so check Mailpit before replaying a confirmation.
Invoice retries use the same storage file and invoice record.

```powershell
docker compose exec -T postgres psql -U orderly -d orderly -c "SELECT id, order_id, kind, status, attempts, last_error FROM outbox_jobs WHERE status = 'failed';"
docker compose exec -T jobs-dispatcher python -m app.job_runtime replay $jobId
```

Stop the stack at the end of a session with `docker compose --profile jobs stop`.

## Catalog cache and performance

The public product detail endpoint can use a separate Redis instance. Set
`CATALOG_CACHE_ENABLED=true` in the local `.env` and restart Uvicorn to enable
it on the VS Code API. The product list and order placement read PostgreSQL.
Cached product details omit inventory counts and expire after 60 seconds.
Committed product edits evict the detail entry. If invalidation fails or races
with an in-flight cache fill, a stale detail can survive until the TTL expires.

Start the database and catalog cache, apply migrations, and run the benchmark
from the project root:

```powershell
docker compose --profile performance up -d postgres catalog-cache
python -m alembic upgrade head
python -m benchmarks.catalog --trials 3 --seconds 25 --users 20 --rps 50
```

The runner compares cache disabled, initially cold, and pre-warmed against the
same 24 products with uniform requests. It rotates case order, starts one local
API per trial, and removes its own catalog fixtures afterwards. CSVs and
summaries are saved under `.orderly-data/benchmarks/`. Compare achieved RPS and
error rates alongside the percentiles and PostgreSQL lookup counts.

## Local observability

```powershell
docker compose --profile performance up -d --build
```

Open the observed API at http://127.0.0.1:18000/docs and use the product list to
find a product ID. Read its detail a few times, then open the provisioned
Orderly dashboard at http://127.0.0.1:13000/d/orderly-local/orderly-local-operations. Prometheus is at
http://127.0.0.1:19090 and scrapes the observed API over the Docker network.
The dashboard shows this API process. The benchmark launches separate processes
and records their measurements in its reports.

The logs include a request ID, normalized route, response status, and elapsed
time. Metric labels use route templates and never include resource IDs.
