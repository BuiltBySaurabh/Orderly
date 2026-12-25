import psycopg
from fastapi import FastAPI, Response, status
from pydantic import ValidationError

from app.catalog import router as catalog_router
from app.config import Settings

app = FastAPI(title="Orderly")
app.include_router(catalog_router)


@app.get("/health/live")
def liveness() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready")
def readiness(response: Response) -> dict[str, str]:
    try:
        settings = Settings()
        with psycopg.connect(
            host=settings.postgres_host,
            port=settings.postgres_port,
            dbname=settings.postgres_db,
            user=settings.postgres_user,
            password=settings.postgres_password.get_secret_value(),
            connect_timeout=3,
        ) as connection:
            connection.execute("SELECT 1")
    except (ValidationError, psycopg.Error):
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not_ready"}

    return {"status": "ready"}