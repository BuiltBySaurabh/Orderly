from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from smtplib import SMTPServerDisconnected
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from kombu.exceptions import OperationalError as BrokerError
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app import documents, job_runtime
from app.auth import Registration, create_user
from app.db import get_session
from app.main import app
from app.models import Invoice, Order, OrderItem, OutboxJob, Product
from app.outbox import (
    MAX_ATTEMPTS,
    claim_due_job,
    complete_job,
    enqueue_post_payment,
    replay_failed_job,
    start_job,
)


@pytest.fixture
def job_client(
    catalog_engine: Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[TestClient]:
    def isolated_session() -> Iterator[Session]:
        with Session(catalog_engine) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, isolated_session)
    monkeypatch.setattr(job_runtime, "get_engine", lambda: catalog_engine)
    monkeypatch.setattr(documents, "get_engine", lambda: catalog_engine)
    monkeypatch.setenv("INVOICE_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("AUTH_JWT_SECRET", "a" * 64)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def paid_order(catalog_engine: Engine) -> tuple[UUID, dict[str, str]]:
    credentials = {
        "email": "paid-owner@example.com",
        "password": "orderly-test-only-password",
    }
    now = datetime.now(UTC)
    with Session(catalog_engine) as session, session.begin():
        user = create_user(session, Registration(**credentials))
        assert user is not None
        product = Product(sku="INVOICE-01", name="Mug & box", price_paise=19950)
        session.add(product)
        session.flush()
        order = Order(
            customer_id=user.id,
            created_at=now,
            reservation_expires_at=now + timedelta(minutes=30),
            status="paid",
            paid_at=now,
            total_paise=39900,
            items=[
                OrderItem(
                    product_id=product.id,
                    sku=product.sku,
                    name=product.name,
                    unit_price_paise=product.price_paise,
                    quantity=2,
                )
            ],
        )
        session.add(order)
        session.flush()
        enqueue_post_payment(session, order.id)
        enqueue_post_payment(session, order.id)
        return order.id, credentials


def test_invoice_is_pending_then_downloadable_only_by_owner(
    job_client: TestClient,
    catalog_engine: Engine,
    paid_order: tuple[UUID, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order_id, credentials = paid_order
    login = job_client.post("/v1/auth/login", json=credentials)
    assert login.status_code == 200
    owner = {"Authorization": f"Bearer {login.json()['access_token']}"}
    invoice_url = f"/v1/orders/{order_id}/invoice"
    assert job_client.get(invoice_url, headers=owner).status_code == 202
    assert job_client.get(invoice_url).status_code == 401

    other = {**credentials, "email": "other-account@example.com"}
    assert job_client.post("/v1/auth/register", json=other).status_code == 201
    other_login = job_client.post("/v1/auth/login", json=other)
    assert other_login.status_code == 200
    other_headers = {"Authorization": f"Bearer {other_login.json()['access_token']}"}
    assert job_client.get(invoice_url, headers=other_headers).status_code == 404

    deliveries = []
    emails = []
    monkeypatch.setattr(
        job_runtime.execute_job,
        "apply_async",
        lambda *, args, retry: deliveries.append(args),
    )
    monkeypatch.setattr(
        documents,
        "send_confirmation",
        lambda order, recipient, settings: emails.append(recipient),
    )

    assert job_runtime.dispatch_batch(10) == 2
    assert len(deliveries) == 2
    for delivery in deliveries:
        job_runtime.execute_job.run(*delivery)
        job_runtime.execute_job.run(*delivery)

    invoice = job_client.get(invoice_url, headers=owner)
    assert invoice.status_code == 200
    assert invoice.content.startswith(b"%PDF-")
    assert invoice.headers["cache-control"] == "private, no-store"
    assert job_client.get(invoice_url, headers=other_headers).status_code == 404
    assert emails == [credentials["email"]]

    with Session(catalog_engine) as session:
        assert session.scalar(select(func.count()).select_from(Invoice)) == 1
        assert sorted(session.scalars(select(OutboxJob.status)).all()) == [
            "succeeded",
            "succeeded",
        ]
        assert session.scalars(select(OutboxJob.attempts)).all() == [1, 1]


def test_failed_publication_returns_job_to_queue(
    job_client: TestClient,
    catalog_engine: Engine,
    paid_order: tuple[UUID, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def offline(*, args, retry):
        raise BrokerError("test broker offline")

    monkeypatch.setattr(job_runtime.execute_job, "apply_async", offline)
    with pytest.raises(BrokerError):
        job_runtime.dispatch_batch(10)

    with Session(catalog_engine) as session:
        jobs = session.scalars(select(OutboxJob)).all()
        assert [job.status for job in jobs] == ["pending", "pending"]
        assert all(job.lease_token is None and job.attempts == 0 for job in jobs)
        assert sum(job.last_error == "Broker publication failed." for job in jobs) == 1


def test_interrupted_worker_loses_its_claim_and_invoice_is_recorded_once(
    catalog_engine: Engine, paid_order: tuple[UUID, dict[str, str]]
) -> None:
    with Session(catalog_engine) as session, session.begin():
        now = datetime.now(UTC)
        confirmation = session.scalars(
            select(OutboxJob).where(OutboxJob.kind == "confirmation")
        ).one()
        confirmation.next_attempt_at = now + timedelta(hours=1)
        delivery = claim_due_job(session, now)
        assert delivery is not None
        work = start_job(session, delivery, now)
        assert work is not None
        assert work.kind == "invoice"

    later = now + timedelta(minutes=2)
    with Session(catalog_engine) as session, session.begin():
        recovered = claim_due_job(session, later)
        assert recovered is not None
        assert recovered.job_id == delivery.job_id
        assert recovered.token != delivery.token
        assert start_job(session, delivery, later) is None
        newer_work = start_job(session, recovered, later)
        assert newer_work is not None

    with Session(catalog_engine) as session, session.begin():
        complete_job(session, work, storage_key="stale.pdf")
        assert session.scalar(select(func.count()).select_from(Invoice)) == 0
        complete_job(session, newer_work, storage_key=f"{newer_work.order_id}.pdf")

    with Session(catalog_engine) as session:
        job = session.get_one(OutboxJob, recovered.job_id)
        assert job.status == "succeeded"
        assert job.attempts == 2


def test_smtp_failure_retries_until_failed_and_supports_operator_replay(
    job_client: TestClient,
    catalog_engine: Engine,
    paid_order: tuple[UUID, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_smtp(order, recipient, settings):
        raise SMTPServerDisconnected("test SMTP offline")

    monkeypatch.setattr(documents, "send_confirmation", broken_smtp)
    with Session(catalog_engine) as session, session.begin():
        invoice_job = session.scalars(
            select(OutboxJob).where(OutboxJob.kind == "invoice")
        ).one()
        invoice_job.next_attempt_at = datetime.now(UTC) + timedelta(hours=1)
        confirmation = session.scalars(
            select(OutboxJob).where(OutboxJob.kind == "confirmation")
        ).one()
        job_id = confirmation.id

    for attempt in range(1, MAX_ATTEMPTS + 1):
        now = datetime.now(UTC)
        with Session(catalog_engine) as session, session.begin():
            session.get_one(OutboxJob, job_id).next_attempt_at = now - timedelta(
                seconds=1
            )
        with Session(catalog_engine) as session, session.begin():
            delivery = claim_due_job(session, now)
            assert delivery is not None
        job_runtime.execute_job.run(str(delivery.job_id), str(delivery.token))
        with Session(catalog_engine) as session:
            job = session.get_one(OutboxJob, job_id)
            assert job.attempts == attempt
            assert job.last_error == "SMTPServerDisconnected"
            assert job.status == ("failed" if attempt == MAX_ATTEMPTS else "pending")
            if job.status == "pending":
                assert job.next_attempt_at > now

    with Session(catalog_engine) as session, session.begin():
        assert replay_failed_job(session, job_id)
        job = session.get_one(OutboxJob, job_id)
        assert job.status == "pending" and job.attempts == 0
