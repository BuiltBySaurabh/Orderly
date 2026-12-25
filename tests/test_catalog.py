from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.catalog import ProductCreate, StockChange, adjust_stock, create_product
from app.db import get_engine, get_session
from app.main import app
from app.models import Base, Product, StockAdjustment


@pytest.fixture
def catalog_engine() -> Iterator[Engine]:
    engine = get_engine()
    schema_name = f"test_catalog_{uuid4().hex}"
    with engine.begin() as connection:
        connection.execute(CreateSchema(schema_name))

    isolated = engine.execution_options(schema_translate_map={None: schema_name})
    try:
        Base.metadata.create_all(isolated)
        yield isolated
    finally:
        with engine.begin() as connection:
            connection.execute(DropSchema(schema_name, cascade=True))


def add_product(session: Session, sku: str) -> Product:
    return create_product(
        session, ProductCreate(sku=sku, name=f"Product {sku}", price_paise=19950)
    )


def test_catalog_lists_active_products_by_sku(
    catalog_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def test_session() -> Iterator[Session]:
        with Session(catalog_engine) as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, test_session)

    with Session(catalog_engine) as session, session.begin():
        add_product(session, "SKU-C")
        hidden = add_product(session, "SKU-B")
        hidden.is_active = False
        hidden_id = hidden.id
        visible_id = add_product(session, "SKU-A").id

    with TestClient(app) as client:
        first = client.get("/v1/products", params={"limit": 1})
        assert first.status_code == 200
        page = first.json()
        assert page["next_cursor"] == "SKU-A"
        assert [item["sku"] for item in page["items"]] == ["SKU-A"]
        assert page["items"][0]["price_paise"] == 19950
        assert page["items"][0]["currency"] == "INR"

        second = client.get(
            "/v1/products", params={"limit": 1, "after": page["next_cursor"]}
        )
        assert second.status_code == 200
        assert [item["sku"] for item in second.json()["items"]] == ["SKU-C"]
        assert second.json()["next_cursor"] is None
        assert client.get(f"/v1/products/{visible_id}").status_code == 200
        assert client.get(f"/v1/products/{hidden_id}").status_code == 404


def test_stock_retry_rejects_changed_payload(catalog_engine: Engine) -> None:
    change = StockChange(request_id=uuid4(), delta=10, reason="Initial stock")

    with Session(catalog_engine) as session, session.begin():
        product_id = add_product(session, "SKU-A").id
        assert adjust_stock(session, product_id, change).on_hand_after == 10

    changed = StockChange(request_id=change.request_id, delta=11, reason=change.reason)
    with (
        pytest.raises(ValueError, match="already used"),
        Session(catalog_engine) as session,
        session.begin(),
    ):
        adjust_stock(session, product_id, changed)

    with Session(catalog_engine) as session:
        assert session.scalar(select(Product.on_hand)) == 10
        assert session.scalar(select(func.count()).select_from(StockAdjustment)) == 1


def test_adjustment_cannot_remove_reserved_stock(catalog_engine: Engine) -> None:
    with Session(catalog_engine) as session, session.begin():
        product = add_product(session, "SKU-A")
        product.on_hand = 10
        product.reserved = 4
        product_id = product.id

    change = StockChange(request_id=uuid4(), delta=-7, reason="Count correction")
    with (
        pytest.raises(ValueError, match="outside its valid range"),
        Session(catalog_engine) as session,
        session.begin(),
    ):
        adjust_stock(session, product_id, change)

    with Session(catalog_engine) as session:
        assert session.scalar(select(Product.on_hand)) == 10
        assert session.scalar(select(func.count()).select_from(StockAdjustment)) == 0


def test_concurrent_stock_retries_apply_once(catalog_engine: Engine) -> None:
    with Session(catalog_engine) as session, session.begin():
        product_id: UUID = add_product(session, "SKU-A").id

    change = StockChange(request_id=uuid4(), delta=10, reason="Initial stock")
    start = Barrier(2, timeout=10)

    def submit_adjustment() -> int:
        with Session(catalog_engine) as session, session.begin():
            session.connection()
            start.wait()
            return adjust_stock(session, product_id, change).on_hand_after

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(submit_adjustment)
        second = workers.submit(submit_adjustment)
        assert first.result() == second.result() == 10

    with Session(catalog_engine) as session:
        assert session.scalar(select(Product.on_hand)) == 10
        assert session.scalar(select(func.count()).select_from(StockAdjustment)) == 1