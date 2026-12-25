import json
import logging
from datetime import UTC, datetime
from time import perf_counter
from uuid import uuid4

from fastapi import Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    Counter,
    Histogram,
    generate_latest,
)
from prometheus_client.core import GaugeMetricFamily
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.db import get_engine
from app.models import OutboxJob, PaymentEvent

logger = logging.getLogger("uvicorn.error.orderly")

HTTP_REQUESTS = Counter(
    "orderly_http_requests_total",
    "Completed HTTP requests.",
    ["method", "route", "status"],
)
HTTP_DURATION = Histogram(
    "orderly_http_request_duration_seconds",
    "HTTP request duration.",
    ["method", "route"],
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
CATALOG_CACHE_READS = Counter(
    "orderly_catalog_cache_reads_total",
    "Public product detail cache outcomes.",
    ["outcome"],
)
CATALOG_CACHE_ERRORS = Counter(
    "orderly_catalog_cache_errors_total",
    "Catalog cache operation failures.",
    ["operation"],
)
CATALOG_DATABASE_READS = Counter(
    "orderly_catalog_database_reads_total",
    "PostgreSQL reads of public product details.",
)
ORDER_CONTENTION = Counter(
    "orderly_order_contention_total",
    "Order operations retried due to database contention.",
)
HTTP_METHODS = {"GET", "POST", "PATCH", "DELETE", "PUT", "OPTIONS", "HEAD"}


class HttpMetrics:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") == "/metrics":
            await self.app(scope, receive, send)
            return

        request_id = uuid4().hex
        started = perf_counter()
        status = 500

        async def send_response(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_response)
        finally:
            duration = perf_counter() - started
            method = scope["method"] if scope["method"] in HTTP_METHODS else "OTHER"
            route = getattr(scope.get("route"), "path", "unmatched")
            HTTP_REQUESTS.labels(method, route, str(status)).inc()
            HTTP_DURATION.labels(method, route).observe(duration)
            if logger.isEnabledFor(logging.INFO):
                logger.info(
                    json.dumps(
                        {
                            "request_id": request_id,
                            "method": method,
                            "route": route,
                            "status": status,
                            "duration_ms": round(duration * 1000, 3),
                        }
                    )
                )


class OperationsCollector:
    def describe(self):
        yield GaugeMetricFamily(
            "orderly_operations_snapshot_up", "Database snapshot available."
        )
        yield GaugeMetricFamily(
            "orderly_outbox_jobs", "Current jobs.", labels=["kind", "status"]
        )
        yield GaugeMetricFamily(
            "orderly_outbox_oldest_active_seconds", "Age of the oldest active job."
        )
        yield GaugeMetricFamily(
            "orderly_payment_events", "Current payment events.", labels=["status"]
        )

    def collect(self):
        up, jobs, age, events = self.describe()
        try:
            with Session(get_engine()) as session:
                job_rows = session.execute(
                    select(
                        OutboxJob.kind,
                        OutboxJob.status,
                        func.count(),
                        func.min(OutboxJob.created_at),
                    ).group_by(OutboxJob.kind, OutboxJob.status)
                ).all()
                event_rows = session.execute(
                    select(PaymentEvent.status, func.count()).group_by(
                        PaymentEvent.status
                    )
                ).all()
        except (SQLAlchemyError, ValidationError):
            up.add_metric([], 0)
            yield up
            return

        up.add_metric([], 1)
        now = datetime.now(UTC)
        oldest = 0.0
        for kind, status, count, created_at in job_rows:
            jobs.add_metric([kind, status], count)
            if status in {"pending", "dispatched", "running"}:
                oldest = max(oldest, (now - created_at).total_seconds())
        age.add_metric([], oldest)
        for status, count in event_rows:
            events.add_metric([status], count)
        yield from (up, jobs, age, events)


REGISTRY.register(OperationsCollector())


def metrics() -> Response:
    return Response(generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST})
