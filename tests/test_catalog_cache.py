from collections.abc import Iterator
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as CacheConnectionError
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import cache, metrics
from app.auth import Registration, create_user
from app.config import CacheSettings
from app.db import get_session
from app.main import app
from app.models import Product


class MemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.available = True

    def get(self, key: str) -> str | None:
        if not self.available:
            raise CacheConnectionError("test cache offline")
        return self.values.get(key)

    def set(self, key: str, value: str, *, ex: int) -> None:
        if not self.available:
            raise CacheConnectionError("test cache offline")
        self.values[key] = value
        self.ttls[key] = ex

    def delete(self, key: str) -> None:
        if not self.available:
            raise CacheConnectionError("test cache offline")
        self.values.pop(key, None)
        self.ttls.pop(key, None)


@pytest.fixture
def catalog(
    catalog_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, MemoryRedis, UUID]]:
    memory = MemoryRedis()

    def test_session() -> Iterator[Session]:
        with Session(catalog_engine) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, test_session)
    monkeypatch.setattr(cache, "active_cache", lambda: memory)
    monkeypatch.setattr(
        cache, "cache_settings", lambda: CacheSettings(catalog_cache_ttl_seconds=60)
    )
    monkeypatch.setattr(metrics, "get_engine", lambda: catalog_engine)
    monkeypatch.setenv("AUTH_JWT_SECRET", "a" * 64)

    with Session(catalog_engine) as session, session.begin():
        product = Product(sku="CACHE-01", name="Ceramic mug", price_paise=19950)
        session.add(product)
        session.flush()
        product_id = product.id

    with TestClient(app) as client:
        yield client, memory, product_id


def test_catalog_detail_hit_returns_cached_payload_and_bounded_metrics(
    catalog: tuple[TestClient, MemoryRedis, UUID], catalog_engine: Engine
) -> None:
    client, memory, product_id = catalog
    path = f"/v1/products/{product_id}"
    database_reads_before = metrics.REGISTRY.get_sample_value(
        "orderly_catalog_database_reads_total"
    )

    first = client.get(path)
    assert first.status_code == 200
    assert first.headers["x-request-id"]
    assert memory.ttls[cache.product_cache_key(product_id)] == 60
    with Session(catalog_engine) as session, session.begin():
        session.get_one(Product, product_id).price_paise = 29950

    hit = client.get(path)
    assert hit.json() == first.json()
    assert "on_hand" not in hit.json()
    assert (
        metrics.REGISTRY.get_sample_value("orderly_catalog_database_reads_total")
        - database_reads_before
        == 1
    )
    listing = client.get("/v1/products")
    assert listing.json()["items"][0]["price_paise"] == 29950

    response = client.get("/metrics")
    assert response.status_code == 200
    assert 'orderly_catalog_cache_reads_total{outcome="hit"}' in response.text
    assert 'route="/v1/products/{product_id}"' in response.text
    assert str(product_id) not in response.text
    assert "orderly_operations_snapshot_up 1.0" in response.text


def test_catalog_falls_back_on_redis_outage_and_can_recover(
    catalog: tuple[TestClient, MemoryRedis, UUID],
) -> None:
    client, memory, product_id = catalog
    memory.available = False
    fallback = client.get(f"/v1/products/{product_id}")
    assert fallback.status_code == 200
    assert fallback.json()["price_paise"] == 19950
    assert not memory.values

    memory.available = True
    assert client.get(f"/v1/products/{product_id}").status_code == 200
    assert cache.product_cache_key(product_id) in memory.values


def test_catalog_recovers_corrupt_payloads_and_does_not_cache_missing_products(
    catalog: tuple[TestClient, MemoryRedis, UUID],
) -> None:
    client, memory, product_id = catalog
    key = cache.product_cache_key(product_id)
    memory.values[key] = "{"
    assert client.get(f"/v1/products/{product_id}").status_code == 200
    assert memory.values[key] != "{"

    missing = uuid4()
    assert client.get(f"/v1/products/{missing}").status_code == 404
    assert cache.product_cache_key(missing) not in memory.values


def test_admin_catalog_invalidates_after_commit(
    catalog: tuple[TestClient, MemoryRedis, UUID],
    catalog_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, memory, product_id = catalog
    password = "catalog-admin-test-password"
    email = "cache-admin@example.com"
    with Session(catalog_engine) as session, session.begin():
        assert create_user(
            session, Registration(email=email, password=password), role="admin"
        )

    login = client.post("/v1/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    path = f"/v1/products/{product_id}"
    admin_path = f"/v1/admin/products/{product_id}"
    key = cache.product_cache_key(product_id)
    assert client.get(path).json()["price_paise"] == 19950

    seen_prices = []
    delete = memory.delete

    def check_commit(key: str) -> None:
        with Session(catalog_engine) as session:
            seen_prices.append(session.get_one(Product, product_id).price_paise)
        delete(key)

    monkeypatch.setattr(memory, "delete", check_commit)
    assert (
        client.patch(
            admin_path, headers=headers, json={"price_paise": 29950}
        ).status_code
        == 200
    )
    assert seen_prices == [29950]
    assert key not in memory.values
    assert client.get(path).json()["price_paise"] == 29950

    memory.available = False
    hidden = client.patch(admin_path, headers=headers, json={"is_active": False})
    assert hidden.status_code == 200
    assert client.get(path).status_code == 404
