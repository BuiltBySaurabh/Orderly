# Orderly

[![CI](https://github.com/BuiltBySaurabh/Orderly/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/BuiltBySaurabh/Orderly/actions/workflows/ci.yml)
[Latest release](https://github.com/BuiltBySaurabh/Orderly/releases/latest) · [Architecture](docs/architecture.md) · [API guide](docs/api.md) · [Contributing](CONTRIBUTING.md)

Orderly is a FastAPI and PostgreSQL order management API for a single retailer.
Customers place INR orders, complete simulated checkout, and download their
invoices. Administrators manage products, adjust stock, and fulfill paid orders.

## Order workflow

1. A customer places an order with an idempotency key. PostgreSQL locks product rows and reserves stock.
2. The local simulator confirms payment. A signed webhook records the event, and the payment processor settles the order once.
3. Background jobs generate an invoice and send a confirmation to Mailpit. The customer can download the PDF.
4. An administrator fulfills the paid order. The ops dashboard shows API latency, cache hits, and job status.

## Screenshots

### API documentation

![Orderly Swagger UI with catalog, authentication, and admin stock endpoints](docs/screenshots/api-docs.png)

### Operations dashboard

![Orderly Grafana dashboard showing API traffic, latency, and Redis cache metrics](docs/screenshots/operations-dashboard.png)

## Run the local demo

Install Python 3.12 and start Docker Desktop with Docker Compose. From the repository root in PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m scripts.release_demo
```

The demo starts a disposable Compose stack with synthetic accounts. It
verifies checkout replay, inventory settlement, invoice and email delivery,
fulfillment, and PostgreSQL restoration. It removes the temporary containers
and volumes afterward and saves `summary.json` and `invoice.pdf` under
`.orderly-data/release/`. [Demo walkthrough and recovery](docs/release-demo.md)

## Develop and test

The [local development guide](docs/local-development.md) covers environment
setup, migrations, Swagger, tests, the jobs stack, and observability.
The [API guide](docs/api.md) shows how to exercise customer and administrator
flows with synthetic data.

In short local catalog trials at roughly 52 requests per second, the median
trial p95 moved from 160 ms without caching to 140 ms with warm Redis. Warm
trials made zero product-detail database reads. The [benchmark report](benchmarks/RESULTS.md)
records the workload, errors, and commands.

## Project resources

- [Architecture and data flow](docs/architecture.md)
- [Local development and operations](docs/local-development.md)
- [AWS deployment assessment and ₹0 spending limit](docs/deployment-assessment.md)
- [Issues](https://github.com/BuiltBySaurabh/Orderly/issues) · [Contributing](CONTRIBUTING.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [Security policy](SECURITY.md)
