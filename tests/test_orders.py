from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app import auth, orders
from app.db import get_session
from app.main import app
from app.models import InventoryMovement, Order, OrderRequest, Product, User

SECRET = "test-only-order-signing-key-" * 3


@pytest.fixture
def client(
    catalog_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    def test_session() -> Iterator[Session]:
        with Session(catalog_engine) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, test_session)
    monkeypatch.setenv("AUTH_JWT_SECRET", SECRET)
    with TestClient(app) as test_client:
        yield test_client


def customer_headers(engine: Engine) -> dict[str, str]:
    with Session(engine) as session, session.begin():
        user = User(email=f"{uuid4().hex}@example.com", password_hash="unused")
        session.add(user)
        session.flush()
        customer_id = user.id

    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": str(customer_id),
            "iss": auth.TOKEN_ISSUER,
            "aud": auth.TOKEN_AUDIENCE,
            "iat": now,
            "exp": now + timedelta(minutes=5),
        },
        SECRET,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid4())}


def seed_products(engine: Engine, *stocks: int) -> list[UUID]:
    with Session(engine) as session, session.begin():
        products = [
            Product(
                sku=f"SKU-{number}",
                name=f"Product {number}",
                price_paise=19950,
                on_hand=stock,
            )
            for number, stock in enumerate(stocks, start=1)
        ]
        session.add_all(products)
        session.flush()
        return [product.id for product in products]


def order_body(*items: tuple[UUID, int]) -> dict[str, list[dict[str, str | int]]]:
    return {
        "items": [
            {"product_id": str(product_id), "quantity": quantity}
            for product_id, quantity in items
        ]
    }


def test_replay_returns_original_body_after_price_change_and_cancellation(
    client: TestClient, catalog_engine: Engine
) -> None:
    first_id, second_id = seed_products(catalog_engine, 5, 5)
    headers = customer_headers(catalog_engine)
    data = order_body((first_id, 1), (second_id, 2))

    first = client.post("/v1/orders", json=data, headers=headers)
    assert first.status_code == 201
    original = first.json()
    assert original["total_paise"] == 59850
    assert original["currency"] == "INR"

    with Session(catalog_engine) as session, session.begin():
        product = session.get_one(Product, first_id)
        product.price_paise = 29950

    order_url = f"/v1/orders/{original['id']}"
    cancelled = client.post(f"{order_url}/cancel", headers=headers)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert (
        client.post(f"{order_url}/cancel", headers=headers).json() == cancelled.json()
    )

    replay = client.post(
        "/v1/orders", json=order_body((second_id, 2), (first_id, 1)), headers=headers
    )
    assert replay.status_code == 201
    assert replay.json() == original
    assert client.get(order_url, headers=headers).json()["status"] == "cancelled"

    changed = client.post(
        "/v1/orders", json=order_body((first_id, 2), (second_id, 2)), headers=headers
    )
    assert changed.status_code == 409

    with Session(catalog_engine) as session:
        assert session.scalars(select(Product.reserved)).all() == [0, 0]
        assert session.scalar(select(func.count()).select_from(Order)) == 1
        assert session.scalar(select(func.count()).select_from(InventoryMovement)) == 4


def test_orders_are_owner_scoped_and_paginated(
    client: TestClient, catalog_engine: Engine
) -> None:
    (product_id,) = seed_products(catalog_engine, 5)
    a = customer_headers(catalog_engine)
    b = {
        **customer_headers(catalog_engine),
        "Idempotency-Key": a["Idempotency-Key"],
    }
    data = order_body((product_id, 1))
    oldest = client.post("/v1/orders", json=data, headers=a)
    other = client.post("/v1/orders", json=data, headers=b)
    latest = client.post(
        "/v1/orders", json=data, headers={**a, "Idempotency-Key": str(uuid4())}
    )
    assert oldest.status_code == other.status_code == latest.status_code == 201
    other_id = other.json()["id"]
    assert client.get(f"/v1/orders/{other_id}", headers=a).status_code == 404
    assert client.post(f"/v1/orders/{other_id}/cancel", headers=a).status_code == 404

    page = client.get("/v1/orders", params={"limit": 1}, headers=a).json()
    assert [order["id"] for order in page["items"]] == [latest.json()["id"]]
    assert page["next_cursor"] == latest.json()["id"]
    second = client.get(
        "/v1/orders", params={"limit": 1, "after": page["next_cursor"]}, headers=a
    ).json()
    assert [order["id"] for order in second["items"]] == [oldest.json()["id"]]
    assert second["next_cursor"] is None
    assert (
        client.get("/v1/orders", params={"after": other_id}, headers=a).status_code
        == 400
    )


def test_failed_cart_leaves_stock_and_request_key_available(
    client: TestClient, catalog_engine: Engine
) -> None:
    available_id, empty_id = seed_products(catalog_engine, 2, 0)
    headers = customer_headers(catalog_engine)
    data = order_body((available_id, 1), (empty_id, 1))

    failed = client.post("/v1/orders", json=data, headers=headers)
    assert failed.status_code == 409
    with Session(catalog_engine) as session, session.begin():
        assert session.get_one(Product, available_id).reserved == 0
        assert session.scalar(select(func.count()).select_from(OrderRequest)) == 0
        assert session.scalar(select(func.count()).select_from(Order)) == 0
        assert session.scalar(select(func.count()).select_from(InventoryMovement)) == 0
        session.get_one(Product, empty_id).on_hand = 1

    assert client.post("/v1/orders", json=data, headers=headers).status_code == 201


def test_create_rejects_duplicate_product_lines(
    client: TestClient, catalog_engine: Engine
) -> None:
    (product_id,) = seed_products(catalog_engine, 5)
    headers = customer_headers(catalog_engine)
    data = order_body((product_id, 1), (product_id, 1))

    assert client.post("/v1/orders", json=data, headers=headers).status_code == 422


@pytest.mark.parametrize("same_key", [False, True], ids=["last-unit", "same-key-retry"])
def test_concurrent_requests_reserve_one_unit(
    client: TestClient,
    catalog_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    same_key: bool,
) -> None:
    (product_id,) = seed_products(catalog_engine, 1)
    first_headers = customer_headers(catalog_engine)
    second_headers = (
        first_headers
        if same_key
        else {**first_headers, "Idempotency-Key": str(uuid4())}
    )
    start = Barrier(2, timeout=10)
    place_order = orders.place_order

    def synchronized_place_order(session, customer_id, request_id, data):
        start.wait()
        return place_order(session, customer_id, request_id, data)

    monkeypatch.setattr(orders, "place_order", synchronized_place_order)

    def submit(headers: dict[str, str]):
        with TestClient(app) as competing_client:
            return competing_client.post(
                "/v1/orders", json=order_body((product_id, 1)), headers=headers
            )

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = list(workers.map(submit, [first_headers, second_headers]))

    if same_key:
        assert first.status_code == second.status_code == 201
        assert first.json() == second.json()
    else:
        assert {first.status_code, second.status_code} == {201, 409}

    with Session(catalog_engine) as session:
        product = session.get_one(Product, product_id)
        assert product.reserved == product.on_hand == 1
        assert session.scalar(select(func.count()).select_from(Order)) == 1
        assert session.scalar(select(func.count()).select_from(InventoryMovement)) == 1


def test_expiry_releases_overdue_orders_only(
    client: TestClient, catalog_engine: Engine
) -> None:
    (product_id,) = seed_products(catalog_engine, 4)
    headers = customer_headers(catalog_engine)
    data = order_body((product_id, 1))
    overdue = client.post("/v1/orders", json=data, headers=headers)
    future = client.post(
        "/v1/orders", json=data, headers={**headers, "Idempotency-Key": str(uuid4())}
    )
    assert overdue.status_code == future.status_code == 201
    overdue_id = UUID(overdue.json()["id"])

    with Session(catalog_engine) as session, session.begin():
        order = session.get_one(Order, overdue_id)
        order.created_at -= timedelta(hours=1)
        order.reservation_expires_at -= timedelta(hours=1)

    with Session(catalog_engine) as session, session.begin():
        assert orders.expire_one_order(session)

    with Session(catalog_engine) as session, session.begin():
        assert not orders.expire_one_order(session)
        assert session.get_one(Product, product_id).reserved == 1

    expired = client.get(f"/v1/orders/{overdue_id}", headers=headers)
    assert expired.json()["status"] == "expired"
    pending = client.get(f"/v1/orders/{future.json()['id']}", headers=headers)
    assert pending.json()["status"] == "pending_payment"
