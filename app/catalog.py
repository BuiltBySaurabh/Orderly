from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_session
from app.models import Product, StockAdjustment

router = APIRouter(prefix="/v1/products", tags=["catalog"])

SessionDep = Annotated[Session, Depends(get_session)]
MAX_STOCK = 2_147_483_647


class ProductCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    sku: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    price_paise: int = Field(gt=0, le=2_147_483_647)


class ProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    sku: str
    name: str
    price_paise: int
    currency: Literal["INR"] = "INR"


class ProductPage(BaseModel):
    items: list[ProductRead]
    next_cursor: str | None


class StockChange(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    request_id: UUID
    delta: int = Field(ge=-MAX_STOCK, le=MAX_STOCK)
    reason: str = Field(min_length=1, max_length=200)

    @field_validator("delta")
    @classmethod
    def reject_zero_delta(cls, value: int) -> int:
        if value == 0:
            raise ValueError("Stock adjustment cannot be zero.")
        return value


@router.get("")
def list_products(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    after: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> ProductPage:
    query = select(Product).where(Product.is_active.is_(True)).order_by(Product.sku)
    if after is not None:
        query = query.where(Product.sku > after)

    products = session.scalars(query.limit(limit + 1)).all()
    items = [ProductRead.model_validate(product) for product in products[:limit]]
    next_cursor = items[-1].sku if len(products) > limit else None
    return ProductPage(items=items, next_cursor=next_cursor)


@router.get("/{product_id}")
def get_product(product_id: UUID, session: SessionDep) -> ProductRead:
    product = session.get(Product, product_id)
    if product is None or not product.is_active:
        raise HTTPException(status_code=404, detail="Product not found.")
    return ProductRead.model_validate(product)


def create_product(session: Session, data: ProductCreate) -> Product:
    product = Product(sku=data.sku, name=data.name, price_paise=data.price_paise)
    session.add(product)
    session.flush()
    return product


def adjust_stock(
    session: Session, product_id: UUID, change: StockChange
) -> StockAdjustment:
    product = session.scalar(
        select(Product)
        .where(Product.id == product_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if product is None:
        raise ValueError("Product not found.")

    existing = session.get(StockAdjustment, (product_id, change.request_id))
    if existing is not None:
        if existing.delta != change.delta or existing.reason != change.reason:
            raise ValueError("Request ID was already used with a different adjustment.")
        return existing

    updated_stock = product.on_hand + change.delta
    if updated_stock < product.reserved or updated_stock > MAX_STOCK:
        raise ValueError("Adjustment would put stock outside its valid range.")

    product.on_hand = updated_stock
    adjustment = StockAdjustment(
        product_id=product_id,
        request_id=change.request_id,
        delta=change.delta,
        reason=change.reason,
        on_hand_after=updated_stock,
    )
    session.add(adjustment)
    session.flush()
    return adjustment
