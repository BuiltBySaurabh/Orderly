from collections.abc import Iterator
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app import auth
from app.auth import Registration, create_user
from app.db import get_session
from app.main import app
from app.models import Product, StockAdjustment, User

PASSWORD = "test-battery-staple-42"
CUSTOMER = "customer@example.com"
ADMIN = "admin@example.com"


@pytest.fixture
def client(
    catalog_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    def test_session() -> Iterator[Session]:
        with Session(catalog_engine) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, test_session)
    monkeypatch.setenv("AUTH_JWT_SECRET", "a" * 64)
    with TestClient(app) as test_client:
        yield test_client


def credentials(email: str) -> dict[str, str]:
    return {"email": email, "password": PASSWORD}


def login_headers(client: TestClient, email: str) -> dict[str, str]:
    response = client.post("/v1/auth/login", json=credentials(email))
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_registration_hashes_password_and_rejects_role_assignment(
    client: TestClient, catalog_engine: Engine
) -> None:
    invalid = client.post(
        "/v1/auth/register", json={**credentials(CUSTOMER), "role": "admin"}
    )
    assert invalid.status_code == 422
    assert PASSWORD not in invalid.text

    created = client.post("/v1/auth/register", json=credentials(CUSTOMER.upper()))
    assert created.status_code == 201
    assert created.json()["role"] == "customer"
    assert created.json()["email"] == CUSTOMER
    assert "password_hash" not in created.json()
    duplicate = client.post("/v1/auth/register", json=credentials(CUSTOMER))
    assert duplicate.status_code == 409

    login_failed = client.post(
        "/v1/auth/login", json={"email": CUSTOMER, "password": "wrong-password"}
    )
    assert login_failed.status_code == 401
    assert login_failed.headers["www-authenticate"] == "Bearer"

    with Session(catalog_engine) as session:
        stored_hash = session.scalar(select(User.password_hash))
        assert stored_hash is not None
        assert stored_hash.startswith("$argon2id$")
        assert PASSWORD not in stored_hash


def test_admin_catalog_checks_role_and_records_retry_once(
    client: TestClient, catalog_engine: Engine
) -> None:
    data = {"sku": "MUG-001", "name": "Ceramic Mug", "price_paise": 19950}
    assert client.post("/v1/admin/products", json=data).status_code == 401
    assert (
        client.post("/v1/auth/register", json=credentials(CUSTOMER)).status_code == 201
    )

    customer = login_headers(client, CUSTOMER)
    assert (
        client.post("/v1/admin/products", json=data, headers=customer).status_code
        == 403
    )

    with Session(catalog_engine) as session, session.begin():
        admin = create_user(session, Registration(**credentials(ADMIN)), role="admin")
        assert admin is not None
        admin_id = admin.id

    headers = login_headers(client, ADMIN)
    product = client.post("/v1/admin/products", json=data, headers=headers)
    assert product.status_code == 201
    product_id = product.json()["id"]
    assert (
        client.post("/v1/admin/products", json=data, headers=headers).status_code == 409
    )

    stock_path = f"/v1/admin/products/{product_id}/stock-adjustments"
    adjustment = {"delta": 10, "reason": "Initial stock"}
    stock_headers = {**headers, "Idempotency-Key": str(uuid4())}
    assert client.post(stock_path, json=adjustment, headers=headers).status_code == 422
    first = client.post(stock_path, json=adjustment, headers=stock_headers)
    replay = client.post(stock_path, json=adjustment, headers=stock_headers)
    assert first.status_code == replay.status_code == 200
    assert first.json() == replay.json()
    assert first.json()["on_hand_after"] == 10

    changed = client.post(
        stock_path, json={**adjustment, "delta": 11}, headers=stock_headers
    )
    assert changed.status_code == 409

    hidden = client.patch(
        f"/v1/admin/products/{product_id}", json={"is_active": False}, headers=headers
    )
    assert hidden.status_code == 200
    assert client.get(f"/v1/products/{product_id}").status_code == 404

    with Session(catalog_engine) as session:
        movement = session.scalars(select(StockAdjustment)).one()
        assert movement.actor_id == admin_id
        assert session.scalar(select(Product.on_hand)) == 10


def test_existing_token_is_denied_after_account_is_disabled(
    client: TestClient, catalog_engine: Engine
) -> None:
    assert (
        client.post("/v1/auth/register", json=credentials(CUSTOMER)).status_code == 201
    )
    headers = login_headers(client, CUSTOMER)
    assert client.get("/v1/auth/me", headers=headers).status_code == 200

    with Session(catalog_engine) as session, session.begin():
        user = session.scalars(select(User)).one()
        user.is_active = False

    assert client.get("/v1/auth/me", headers=headers).status_code == 401


def test_expired_token_is_denied(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        client.post("/v1/auth/register", json=credentials(CUSTOMER)).status_code == 201
    )
    monkeypatch.setattr(auth, "TOKEN_LIFETIME", timedelta(seconds=-1))

    headers = login_headers(client, CUSTOMER)
    assert client.get("/v1/auth/me", headers=headers).status_code == 401
