from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError

from app.auth import AdminUser
from app.cache import invalidate_product
from app.catalog import (
    ProductCreate,
    ProductNotFoundError,
    ProductRead,
    StockChange,
    StockChangeInput,
    adjust_stock,
    create_product,
)
from app.db import SessionDep
from app.models import Product

router = APIRouter(prefix="/v1/admin/products", tags=["admin catalog"])


class ProductUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=200)
    price_paise: int | None = Field(default=None, gt=0, le=2_147_483_647)
    is_active: bool | None = None


class StockAdjustmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    product_id: UUID
    request_id: UUID
    delta: int
    reason: str
    on_hand_after: int


@router.post("", status_code=201)
def add_product(
    data: ProductCreate, session: SessionDep, admin: AdminUser
) -> ProductRead:
    try:
        product = create_product(session, data)
        result = ProductRead.model_validate(product)
        session.commit()
    except IntegrityError as error:
        session.rollback()
        if getattr(error.orig, "sqlstate", None) != "23505":
            raise
        raise HTTPException(status_code=409, detail="SKU already exists.") from error
    return result


@router.patch("/{product_id}")
def update_product(
    product_id: UUID, data: ProductUpdate, session: SessionDep, admin: AdminUser
) -> ProductRead:
    changes = data.model_dump(exclude_unset=True)
    if any(value is None for value in changes.values()):
        raise HTTPException(status_code=422, detail="Product fields cannot be null.")

    product = session.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found.")

    for field, value in changes.items():
        setattr(product, field, value)
    result = ProductRead.model_validate(product)
    session.commit()
    if changes:
        invalidate_product(product_id)
    return result


@router.post("/{product_id}/stock-adjustments")
def change_stock(
    product_id: UUID,
    data: StockChangeInput,
    request_id: Annotated[UUID, Header(alias="Idempotency-Key")],
    session: SessionDep,
    admin: AdminUser,
) -> StockAdjustmentRead:
    change = StockChange(request_id=request_id, delta=data.delta, reason=data.reason)
    try:
        adjustment = adjust_stock(session, product_id, change, actor_id=admin.id)
    except ProductNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error

    result = StockAdjustmentRead.model_validate(adjustment)
    session.commit()
    return result
