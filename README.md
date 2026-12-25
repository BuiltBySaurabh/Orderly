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