from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from time import time
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app.db import get_session
from app.main import app
from app.models import (
    InventoryMovement,
    Order,
    OutboxJob,
    PaymentAttempt,
    PaymentEvent,
    Product,
)
from app.orders import expire_one_order, set_order_lock_timeout
from app.payments import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WEBHOOK_PATH,
    PaymentNotice,
    process_one_event,
    signature,
    signed_notice,
    simulator_mark_paid,
)

WEBHOOK_SECRET = "local-webhook-test-secret-" * 3
PASSWORD = "test-only-login-password-42"


@pytest.fixture
def client(
    catalog_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    def test_session() -> Iterator[Session]:
        with Session(catalog_engine) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, test_session)
    monkeypatch.setenv("AUTH_JWT_SECRET", "j" * 64)
    monkeypatch.setenv("PAYMENT_WEBHOOK_SECRET", WEBHOOK_SECRET)
    with TestClient(app) as test_client:
        yield test_client


def customer(client: TestClient) -> dict[str, str]:
    credentials = {"email": f"{uuid4().hex}@example.com", "password": PASSWORD}
    assert client.post("/v1/auth/register", json=credentials).status_code == 201
    logged_in = client.post("/v1/auth/login", json=credentials)
    assert logged_in.status_code == 200
    return {"Authorization": f"Bearer {logged_in.json()['access_token']}"}


@pytest.fixture
def pending_order(
    client: TestClient, catalog_engine: Engine
) -> tuple[dict[str, str], UUID]:
    with Session(catalog_engine) as session, session.begin():
        product = Product(
            sku="PAY-01", name="Payment test", price_paise=19950, on_hand=5
        )
        session.add(product)
        session.flush()
        product_id = product.id

    headers = customer(client)
    order = client.post(
        "/v1/orders",
        json={"items": [{"product_id": str(product_id), "quantity": 2}]},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )
    assert order.status_code == 201
    return headers, UUID(order.json()["id"])


def open_checkout(
    client: TestClient, pending_order: tuple[dict[str, str], UUID]
) -> dict:
    headers, order_id = pending_order
    response = client.post(f"/v1/orders/{order_id}/checkout", headers=headers)
    assert response.status_code == 200
    return response.json()


def notice_from(checkout: dict) -> PaymentNotice:
    return PaymentNotice(
        event_id=uuid4(),
        order_id=checkout["order_id"],
        provider_session_id=checkout["provider_session_id"],
        amount_paise=checkout["amount_paise"],
        currency=checkout["currency"],
    )


def deliver(client: TestClient, notice: PaymentNotice):
    body, headers = signed_notice(notice, WEBHOOK_SECRET)
    return client.post(WEBHOOK_PATH, content=body, headers=headers)


def reconcile(engine: Engine) -> bool:
    with Session(engine) as session, session.begin():
        set_order_lock_timeout(session)
        return process_one_event(session)


def assert_inventory(
    engine: Engine, on_hand: int, reserved: int, paid_movements: int
) -> None:
    with Session(engine) as session:
        product = session.scalars(select(Product)).one()
        assert (product.on_hand, product.reserved) == (on_hand, reserved)
        assert (
            session.scalar(
                select(func.count())
                .select_from(InventoryMovement)
                .where(InventoryMovement.kind == "payment_confirmed")
            )
            == paid_movements
        )


def make_overdue(engine: Engine, order_id: UUID) -> None:
    with Session(engine) as session, session.begin():
        order = session.get_one(Order, order_id)
        order.created_at -= timedelta(hours=1)
        order.reservation_expires_at -= timedelta(hours=1)


def test_checkout_is_owned_and_creates_one_session(
    client: TestClient, pending_order: tuple[dict[str, str], UUID]
) -> None:
    _, order_id = pending_order
    assert client.post(f"/v1/orders/{order_id}/checkout").status_code == 401
    assert (
        client.post(
            f"/v1/orders/{order_id}/checkout", headers=customer(client)
        ).status_code
        == 404
    )
    first = open_checkout(client, pending_order)
    assert open_checkout(client, pending_order) == first
    assert first["amount_paise"] == 39900
    assert first["currency"] == "INR"


def test_webhook_replays_settle_inventory_once(
    client: TestClient,
    pending_order: tuple[dict[str, str], UUID],
    catalog_engine: Engine,
) -> None:
    headers, order_id = pending_order
    open_checkout(client, pending_order)
    with Session(catalog_engine) as session, session.begin():
        notice = simulator_mark_paid(session, order_id, uuid4())

    assert deliver(client, notice).status_code == 202
    assert deliver(client, notice).status_code == 202
    assert (
        deliver(
            client, notice.model_copy(update={"amount_paise": notice.amount_paise + 1})
        ).status_code
        == 409
    )
    assert (
        deliver(client, notice.model_copy(update={"event_id": uuid4()})).status_code
        == 202
    )
    assert (
        client.get(f"/v1/orders/{order_id}", headers=headers).json()["status"]
        == "pending_payment"
    )

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = (
            workers.submit(reconcile, catalog_engine),
            workers.submit(reconcile, catalog_engine),
        )
        assert first.result() and second.result()

    assert (
        client.get(f"/v1/orders/{order_id}", headers=headers).json()["status"] == "paid"
    )
    assert_inventory(catalog_engine, 3, 0, 1)
    with Session(catalog_engine) as session:
        assert session.scalars(select(PaymentEvent.status)).all() == [
            "processed",
            "processed",
        ]
        assert sorted(session.scalars(select(OutboxJob.kind)).all()) == [
            "confirmation",
            "invoice",
        ]


def test_tampered_and_stale_webhooks_are_not_saved(
    client: TestClient,
    pending_order: tuple[dict[str, str], UUID],
    catalog_engine: Engine,
) -> None:
    notice = notice_from(open_checkout(client, pending_order))
    body, headers = signed_notice(notice, WEBHOOK_SECRET)
    assert (
        client.post(WEBHOOK_PATH, content=body + b" ", headers=headers).status_code
        == 400
    )

    timestamp = str(int(time()) - 301)
    headers[TIMESTAMP_HEADER] = timestamp
    headers[SIGNATURE_HEADER] = signature(WEBHOOK_SECRET, timestamp, body)
    assert client.post(WEBHOOK_PATH, content=body, headers=headers).status_code == 400
    assert not reconcile(catalog_engine)


def test_wrong_payment_amount_is_rejected_without_stock_changes(
    client: TestClient,
    pending_order: tuple[dict[str, str], UUID],
    catalog_engine: Engine,
) -> None:
    _, order_id = pending_order
    open_checkout(client, pending_order)
    with Session(catalog_engine) as session, session.begin():
        notice = simulator_mark_paid(session, order_id, uuid4())

    wrong_amount = notice.model_copy(update={"amount_paise": notice.amount_paise - 1})
    assert deliver(client, wrong_amount).status_code == 202
    assert reconcile(catalog_engine)
    with Session(catalog_engine) as session:
        assert session.get_one(PaymentEvent, notice.event_id).status == "rejected"
        assert session.get_one(Order, order_id).status == "pending_payment"
    assert_inventory(catalog_engine, 5, 2, 0)


@pytest.mark.parametrize("close_by", ["cancelled", "expired"])
def test_closed_checkout_cannot_be_reopened_by_a_late_event(
    client: TestClient,
    pending_order: tuple[dict[str, str], UUID],
    catalog_engine: Engine,
    close_by: str,
) -> None:
    headers, order_id = pending_order
    notice = notice_from(open_checkout(client, pending_order))
    if close_by == "expired":
        make_overdue(catalog_engine, order_id)
        with Session(catalog_engine) as session, session.begin():
            assert expire_one_order(session)
    else:
        assert (
            client.post(f"/v1/orders/{order_id}/cancel", headers=headers).status_code
            == 200
        )

    assert deliver(client, notice).status_code == 202
    assert reconcile(catalog_engine)
    with Session(catalog_engine) as session:
        assert session.get_one(PaymentEvent, notice.event_id).status == "rejected"
        assert session.get_one(Order, order_id).status == close_by
    assert_inventory(catalog_engine, 5, 0, 0)


def test_confirmed_provider_payment_protects_reservation_during_delivery_gap(
    client: TestClient,
    pending_order: tuple[dict[str, str], UUID],
    catalog_engine: Engine,
) -> None:
    headers, order_id = pending_order
    open_checkout(client, pending_order)
    with Session(catalog_engine) as session, session.begin():
        notice = simulator_mark_paid(session, order_id, uuid4())

    make_overdue(catalog_engine, order_id)
    with Session(catalog_engine) as session, session.begin():
        assert not expire_one_order(session)
    assert (
        client.post(f"/v1/orders/{order_id}/cancel", headers=headers).status_code == 409
    )
    assert_inventory(catalog_engine, 5, 2, 0)

    assert deliver(client, notice).status_code == 202
    assert reconcile(catalog_engine)
    assert_inventory(catalog_engine, 3, 0, 1)


def test_early_event_is_retried_when_provider_state_changes(
    client: TestClient,
    pending_order: tuple[dict[str, str], UUID],
    catalog_engine: Engine,
) -> None:
    _, order_id = pending_order
    notice = notice_from(open_checkout(client, pending_order))
    assert deliver(client, notice).status_code == 202
    assert reconcile(catalog_engine)
    assert not reconcile(catalog_engine)

    with Session(catalog_engine) as session, session.begin():
        event = session.get_one(PaymentEvent, notice.event_id)
        assert event.status == "pending"
        assert event.attempts == 1
        assert event.next_attempt_at > datetime.now(UTC)
        simulator_mark_paid(session, order_id, notice.event_id)
        event.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)

    assert reconcile(catalog_engine)
    assert_inventory(catalog_engine, 3, 0, 1)


def test_cancel_and_simulator_confirmation_serialize_on_order(
    client: TestClient,
    pending_order: tuple[dict[str, str], UUID],
    catalog_engine: Engine,
) -> None:
    headers, order_id = pending_order
    open_checkout(client, pending_order)
    start = Barrier(2, timeout=10)

    def cancel():
        with TestClient(app) as other_client:
            start.wait()
            return other_client.post(f"/v1/orders/{order_id}/cancel", headers=headers)

    def confirm() -> PaymentNotice | None:
        start.wait()
        try:
            with Session(catalog_engine) as session, session.begin():
                set_order_lock_timeout(session)
                return simulator_mark_paid(session, order_id, uuid4())
        except HTTPException as error:
            assert error.status_code == 409
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        cancellation, confirmation = workers.submit(cancel), workers.submit(confirm)
        status = cancellation.result().status_code
        notice = confirmation.result()

    if notice is None:
        assert status == 200
        with Session(catalog_engine) as session:
            assert session.get_one(PaymentAttempt, order_id).provider_status == "closed"
        assert_inventory(catalog_engine, 5, 0, 0)
    else:
        assert status == 409
        assert deliver(client, notice).status_code == 202
        assert reconcile(catalog_engine)
        assert_inventory(catalog_engine, 3, 0, 1)
