import psycopg
from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.admin_catalog import router as admin_catalog_router
from app.admin_orders import router as admin_orders_router
from app.auth import router as auth_router
from app.catalog import router as catalog_router
from app.config import Settings
from app.documents import router as documents_router
from app.metrics import HttpMetrics, metrics
from app.orders import router as orders_router
from app.payments import router as payments_router

app = FastAPI(title="Orderly")
app.add_middleware(HttpMetrics)
app.add_api_route("/metrics", metrics, methods=["GET"], include_in_schema=False)
app.include_router(catalog_router)
app.include_router(auth_router)
app.include_router(admin_catalog_router)
app.include_router(admin_orders_router)
app.include_router(orders_router)
app.include_router(payments_router)
app.include_router(documents_router)


@app.exception_handler(RequestValidationError)
async def validation_error_response(
    request: Request, error: RequestValidationError
) -> JSONResponse:
    details = [
        {"loc": item["loc"], "msg": item["msg"], "type": item["type"]}
        for item in error.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": details})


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
