# Contributing to Orderly

Use a [GitHub issue](https://github.com/BuiltBySaurabh/Orderly/issues) to report a
bug or propose a feature. Include the release or commit, the account role, the
route, and the expected and actual behavior. Use synthetic data and follow the
[Code of Conduct](CODE_OF_CONDUCT.md). Send vulnerability reports through the
[security policy](SECURITY.md).

## Start a change

Follow the [local setup](docs/local-development.md) and review the
[architecture notes](docs/architecture.md) for the affected feature. Create a
branch from the current `main`. If you use a fork, sync it with the upstream
repository before branching.

```powershell
git switch main
git pull --ff-only origin main
git switch -c feature/short-description
```

Keep changes focused. Include migrations when the schema changes and update the
documentation if a route, environment variable, or operating procedure changes.

## Verify and submit

With your virtual environment active and PostgreSQL running:

```powershell
python -m ruff check .
python -m pytest -q
python -m alembic check
git diff --check
```

For a change involving payment processing, invoices, or fulfillment, also run
`python -m scripts.release_demo`. For an authorization change, check the
allowed role and an account that should be denied. For a performance change,
record the workload, achieved throughput, and error rates alongside latency.

Open a pull request into `main`. Explain why the change is needed, record the
checks you ran, and call out migration or configuration steps. Keep passwords,
tokens, real customer data, and generated local artifacts out of examples and
commits.
