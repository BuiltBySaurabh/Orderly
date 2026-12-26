from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.auth import Registration, create_user
from app.db import get_session
from app.main import app
from app.models import Order, OrderItem, Product

PASSWORD = "admin-orders-test-password"


@pytest.fixture
def client(
    catalog_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    def isolated_session() -> Iterator[Session]:
        with Session(catalog_engine) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, isolated_session)
    monkeypatch.setenv("AUTH_JWT_SECRET", "a" * 64)
    with TestClient(app) as test_client:
        yield test_client


def login(client: TestClient, email: str) -> dict[str, str]:
    response = client.post(
        "/v1/auth/login", json={"email": email, "password": PASSWORD}
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
def orders(catalog_engine: Engine) -> tuple[UUID, UUID]:
    with Session(catalog_engine) as session, session.begin():
        admin = create_user(
            session,
            Registration(email="admin@example.com", password=PASSWORD),
            role="admin",
        )
        customer = create_user(
            session, Registration(email="buyer@example.com", password=PASSWORD)
        )
        assert admin is not None and customer is not None
        product = Product(sku="ADMIN-01", name="Demo mug", price_paise=19950, on_hand=3)
        session.add(product)
        session.flush()
        now = datetime.now(UTC)
        pending, paid = [
            Order(
                customer_id=customer.id,
                status=status,
                total_paise=19950,
                created_at=now + timedelta(seconds=index),
                reservation_expires_at=now + timedelta(minutes=30),
                paid_at=now if status == "paid" else None,
                items=[
                    OrderItem(
                        product_id=product.id,
                        sku=product.sku,
                        name=product.name,
                        unit_price_paise=product.price_paise,
                        quantity=1,
                    )
                ],
            )
            for index, status in enumerate(("pending_payment", "paid"))
        ]
        session.add_all([pending, paid])
        session.flush()
        return pending.id, paid.id


def test_admin_order_list_and_detail_require_admin(
    client: TestClient, orders: tuple[UUID, UUID]
) -> None:
    pending_id, paid_id = orders
    base = "/v1/admin/orders"
    customer = login(client, "buyer@example.com")
    admin = login(client, "admin@example.com")
    assert client.get(base).status_code == 401
    assert client.get(base, headers=customer).status_code == 403
    assert client.get(f"{base}/{paid_id}", headers=customer).status_code == 403

    first = client.get(base, params={"limit": 1}, headers=admin)
    assert first.status_code == 200
    assert first.json()["items"][0]["id"] == str(paid_id)
    second = client.get(
        base, params={"limit": 1, "after": first.json()["next_cursor"]}, headers=admin
    )
    assert second.json()["items"][0]["id"] == str(pending_id)
    detail = client.get(f"{base}/{paid_id}", headers=admin)
    assert detail.status_code == 200
    assert detail.json()["paid_at"] and detail.json()["customer_id"]


def test_only_paid_orders_can_be_fulfilled_and_replayed(
    client: TestClient, orders: tuple[UUID, UUID], catalog_engine: Engine
) -> None:
    pending_id, paid_id = orders
    admin = login(client, "admin@example.com")
    customer = login(client, "buyer@example.com")
    base = "/v1/admin/orders"
    pending = client.post(f"{base}/{pending_id}/fulfill", headers=admin)
    assert pending.status_code == 409
    assert client.post(f"{base}/{paid_id}/fulfill", headers=customer).status_code == 403
    fulfilled = client.post(f"{base}/{paid_id}/fulfill", headers=admin)
    replay = client.post(f"{base}/{paid_id}/fulfill", headers=admin)
    assert fulfilled.status_code == replay.status_code == 200
    assert fulfilled.json() == replay.json()
    assert fulfilled.json()["status"] == "fulfilled"

    with Session(catalog_engine) as session:
        paid = session.get_one(Order, paid_id)
        product_id = UUID(fulfilled.json()["items"][0]["product_id"])
        assert paid.paid_at is not None
        assert session.get_one(Product, product_id).on_hand == 3
