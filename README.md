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
