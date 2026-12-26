from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, selectinload

from app.auth import CurrentUser
from app.db import SessionDep
from app.metrics import ORDER_CONTENTION
from app.models import (
    InventoryMovement,
    Order,
    OrderItem,
    OrderRequest,
    PaymentAttempt,
    Product,
    User,
)

router = APIRouter(prefix="/v1/orders", tags=["orders"])
RESERVATION_WINDOW = timedelta(minutes=30)
OrderStatus = Literal["pending_payment", "paid", "cancelled", "expired", "fulfilled"]
ClosureStatus = Literal["cancelled", "expired"]


class OrderLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: UUID
    quantity: int = Field(strict=True, ge=1, le=1_000)


class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[OrderLine] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def reject_duplicate_products(self) -> "OrderCreate":
        if len({item.product_id for item in self.items}) != len(self.items):
            raise ValueError("Use one line per product.")
        return self


class OrderItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    product_id: UUID
    sku: str
    name: str
    unit_price_paise: int
    quantity: int


class OrderSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: OrderStatus
    currency: Literal["INR"]
    total_paise: int
    created_at: datetime
    reservation_expires_at: datetime
    closed_at: datetime | None


class OrderRead(OrderSummary):
    items: list[OrderItemRead]


class OrderPage(BaseModel):
    items: list[OrderSummary]
    next_cursor: UUID | None


def require_customer(user: CurrentUser) -> User:
    if user.role != "customer":
        raise HTTPException(status_code=403, detail="Customer access required.")
    return user


Customer = Annotated[User, Depends(require_customer)]


def lock_products(session: Session, product_ids: Iterable[UUID]) -> dict[UUID, Product]:
    products = session.scalars(
        select(Product)
        .where(Product.id.in_(tuple(product_ids)))
        .order_by(Product.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    return {product.id: product for product in products}


def set_order_lock_timeout(session: Session) -> None:
    session.execute(text("SET LOCAL lock_timeout = '3s'"))


def save_order_change[T](session: Session, change: Callable[[], T]) -> T:
    try:
        set_order_lock_timeout(session)
        result = change()
        session.commit()
    except HTTPException:
        session.rollback()
        raise
    except DBAPIError as error:
        session.rollback()
        if getattr(error.orig, "sqlstate", None) not in {"55P03", "40P01", "40001"}:
            raise
        ORDER_CONTENTION.inc()
        raise HTTPException(
            status_code=503,
            detail="Order operation is busy. Retry shortly.",
            headers={"Retry-After": "1"},
        ) from error
    return result


def find_order(
    session: Session, customer_id: UUID, order_id: UUID, *, lock: bool = False
) -> Order:
    query = (
        select(Order)
        .where(Order.id == order_id, Order.customer_id == customer_id)
        .options(selectinload(Order.items))
    )
    if lock:
        query = query.with_for_update()

    order = session.scalar(query)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    return order


def order_fingerprint(quantities: dict[UUID, int]) -> str:
    canonical = "\n".join(
        f"{product_id}:{quantity}"
        for product_id, quantity in sorted(quantities.items())
    )
    return sha256(canonical.encode()).hexdigest()


def place_order(
    session: Session, customer_id: UUID, request_id: UUID, data: OrderCreate
) -> OrderRead:
    quantities = {item.product_id: item.quantity for item in data.items}
    fingerprint = order_fingerprint(quantities)
    order_id = uuid4()
    claim = session.scalar(
        insert(OrderRequest)
        .values(
            customer_id=customer_id,
            request_id=request_id,
            fingerprint=fingerprint,
            order_id=order_id,
        )
        .on_conflict_do_nothing(index_elements=["customer_id", "request_id"])
        .returning(OrderRequest)
    )
    if claim is None:
        stored = session.get(OrderRequest, (customer_id, request_id))
        if stored is None or stored.response_body is None:
            raise RuntimeError("Completed order request is missing its response.")
        if stored.fingerprint != fingerprint:
            raise HTTPException(
                status_code=409,
                detail="Idempotency key was used for a different order.",
            )
        return OrderRead.model_validate(stored.response_body)

    products = lock_products(session, quantities)
    items: list[OrderItem] = []
    for product_id, quantity in sorted(quantities.items()):
        product = products.get(product_id)
        if product is None or not product.is_active:
            raise HTTPException(status_code=409, detail="A product is unavailable.")
        if product.on_hand - product.reserved < quantity:
            raise HTTPException(status_code=409, detail="Insufficient available stock.")

        items.append(
            OrderItem(
                product_id=product_id,
                sku=product.sku,
                name=product.name,
                unit_price_paise=product.price_paise,
                quantity=quantity,
            )
        )

    now = datetime.now(UTC)
    order = Order(
        id=order_id,
        customer_id=customer_id,
        status="pending_payment",
        currency="INR",
        created_at=now,
        reservation_expires_at=now + RESERVATION_WINDOW,
        total_paise=sum(item.unit_price_paise * item.quantity for item in items),
        items=items,
    )
    session.add(order)
    session.flush()

    for item in items:
        products[item.product_id].reserved += item.quantity
        session.add(
            InventoryMovement(
                order_id=order_id,
                product_id=item.product_id,
                actor_id=customer_id,
                kind="reserved",
                reserved_delta=item.quantity,
            )
        )
    result = OrderRead.model_validate(order)
    claim.response_body = result.model_dump(mode="json")
    return result


def release_reservation(
    session: Session, order: Order, status: ClosureStatus, actor_id: UUID | None = None
) -> bool:
    if order.status != "pending_payment":
        raise HTTPException(status_code=409, detail="Order has no pending reservation.")

    attempt = session.get(PaymentAttempt, order.id)
    if attempt is not None:
        if attempt.provider_status == "paid":
            return False
        attempt.provider_status = "closed"

    products = lock_products(session, (item.product_id for item in order.items))
    for item in order.items:
        products[item.product_id].reserved -= item.quantity
        session.add(
            InventoryMovement(
                order_id=order.id,
                product_id=item.product_id,
                actor_id=actor_id,
                kind=status,
                reserved_delta=-item.quantity,
            )
        )
    order.status = status
    order.closed_at = datetime.now(UTC)
    return True


def cancel_order(session: Session, customer_id: UUID, order_id: UUID) -> OrderRead:
    order = find_order(session, customer_id, order_id, lock=True)
    if order.status != "cancelled" and not release_reservation(
        session, order, "cancelled", actor_id=customer_id
    ):
        raise HTTPException(status_code=409, detail="Payment is already confirmed.")
    return OrderRead.model_validate(order)


def expire_one_order(session: Session) -> bool:
    provider_paid = (
        select(PaymentAttempt.order_id)
        .where(
            PaymentAttempt.order_id == Order.id,
            PaymentAttempt.provider_status == "paid",
        )
        .exists()
    )
    due_orders = (
        select(Order)
        .where(
            Order.status == "pending_payment",
            Order.reservation_expires_at <= datetime.now(UTC),
            ~provider_paid,
        )
        .order_by(Order.reservation_expires_at, Order.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .options(selectinload(Order.items))
    )
    while (order := session.scalar(due_orders)) is not None:
        if release_reservation(session, order, "expired"):
            return True
    return False


@router.post("", status_code=201)
def create(
    data: OrderCreate,
    request_id: Annotated[UUID, Header(alias="Idempotency-Key")],
    session: SessionDep,
    customer: Customer,
) -> OrderRead:
    return save_order_change(
        session, lambda: place_order(session, customer.id, request_id, data)
    )


def order_page(
    session: Session, *, customer_id: UUID | None, limit: int, after: UUID | None
) -> OrderPage:
    scope = () if customer_id is None else (Order.customer_id == customer_id,)
    query = select(Order).where(*scope)
    if after is not None:
        cursor = session.execute(
            select(Order.created_at, Order.id).where(Order.id == after, *scope)
        ).one_or_none()
        if cursor is None:
            raise HTTPException(status_code=400, detail="Invalid order cursor.")
        query = query.where(
            tuple_(Order.created_at, Order.id) < tuple_(cursor.created_at, cursor.id)
        )

    orders = session.scalars(
        query.order_by(Order.created_at.desc(), Order.id.desc()).limit(limit + 1)
    ).all()
    items = [OrderSummary.model_validate(order) for order in orders[:limit]]
    next_cursor = items[-1].id if len(orders) > limit else None
    return OrderPage(items=items, next_cursor=next_cursor)


@router.get("")
def list_orders(
    session: SessionDep,
    customer: Customer,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    after: UUID | None = None,
) -> OrderPage:
    return order_page(session, customer_id=customer.id, limit=limit, after=after)


@router.get("/{order_id}")
def detail(order_id: UUID, session: SessionDep, customer: Customer) -> OrderRead:
    return OrderRead.model_validate(find_order(session, customer.id, order_id))


@router.post("/{order_id}/cancel")
def cancel(order_id: UUID, session: SessionDep, customer: Customer) -> OrderRead:
    return save_order_change(
        session, lambda: cancel_order(session, customer.id, order_id)
    )
