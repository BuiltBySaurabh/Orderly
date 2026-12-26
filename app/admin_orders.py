from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.auth import require_admin
from app.db import SessionDep
from app.models import Order
from app.orders import OrderPage, OrderRead, order_page, save_order_change

router = APIRouter(
    prefix="/v1/admin/orders",
    tags=["admin orders"],
    dependencies=[Depends(require_admin)],
)


class AdminOrderRead(OrderRead):
    customer_id: UUID
    paid_at: datetime | None


def get_order(session: Session, order_id: UUID, *, lock: bool = False) -> Order:
    query = select(Order).where(Order.id == order_id).options(selectinload(Order.items))
    if lock:
        query = query.with_for_update()
    order = session.scalar(query)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    return order


@router.get("")
def list_all_orders(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    after: UUID | None = None,
) -> OrderPage:
    return order_page(session, customer_id=None, limit=limit, after=after)


@router.get("/{order_id}")
def get_order_detail(order_id: UUID, session: SessionDep) -> AdminOrderRead:
    return AdminOrderRead.model_validate(get_order(session, order_id))


def fulfill_order(session: Session, order_id: UUID) -> AdminOrderRead:
    order = get_order(session, order_id, lock=True)
    if order.status not in {"paid", "fulfilled"}:
        raise HTTPException(
            status_code=409, detail="Only paid orders can be fulfilled."
        )
    order.status = "fulfilled"
    return AdminOrderRead.model_validate(order)


@router.post("/{order_id}/fulfill")
def fulfill(order_id: UUID, session: SessionDep) -> AdminOrderRead:
    return save_order_change(session, lambda: fulfill_order(session, order_id))
