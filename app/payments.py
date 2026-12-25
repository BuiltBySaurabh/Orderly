import hmac
from datetime import UTC, datetime, timedelta
from time import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, selectinload

from app.config import PaymentSettings
from app.db import SessionDep
from app.models import InventoryMovement, Order, PaymentAttempt, PaymentEvent
from app.orders import Customer, find_order, lock_products, save_order_change
from app.outbox import enqueue_post_payment

router = APIRouter(prefix="/v1", tags=["simulated payments"])
WEBHOOK_PATH = "/v1/webhooks/simulator"
SIGNATURE_HEADER = "X-Orderly-Signature"
TIMESTAMP_HEADER = "X-Orderly-Timestamp"
MAX_BODY_BYTES = 4096
MAX_SIGNATURE_AGE_SECONDS = 300
MAX_EVENT_ATTEMPTS = 6


class CheckoutRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_id: UUID
    provider_session_id: UUID
    provider_status: Literal["open", "paid", "closed"]
    amount_paise: int
    currency: Literal["INR"]


class PaymentNotice(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    event_id: UUID
    order_id: UUID
    provider_session_id: UUID
    amount_paise: int = Field(strict=True, gt=0, le=9_223_372_036_854_775_807)
    currency: str = Field(pattern=r"^[A-Z]{3}$")


class WebhookReceipt(BaseModel):
    received: Literal[True] = True


def ensure_checkout_open(order: Order) -> None:
    if (
        order.status != "pending_payment"
        or order.reservation_expires_at <= datetime.now(UTC)
    ):
        raise HTTPException(status_code=409, detail="Order has no open reservation.")


def open_checkout(session: Session, order_id: UUID, customer_id: UUID) -> CheckoutRead:
    order = find_order(session, customer_id, order_id, lock=True)
    ensure_checkout_open(order)
    attempt = session.get(PaymentAttempt, order_id)
    if attempt is None:
        attempt = PaymentAttempt(
            order_id=order.id, amount_paise=order.total_paise, currency=order.currency
        )
        session.add(attempt)
        session.flush()
    return CheckoutRead.model_validate(attempt)


@router.post("/orders/{order_id}/checkout")
def checkout(order_id: UUID, session: SessionDep, customer: Customer) -> CheckoutRead:
    return save_order_change(
        session, lambda: open_checkout(session, order_id, customer.id)
    )


def simulator_mark_paid(
    session: Session, order_id: UUID, event_id: UUID
) -> PaymentNotice:
    order = session.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found.")

    attempt = session.get(PaymentAttempt, order_id)
    if attempt is None:
        raise HTTPException(status_code=409, detail="Open checkout first.")

    if attempt.provider_status != "paid":
        ensure_checkout_open(order)
        if attempt.provider_status != "open":
            raise HTTPException(status_code=409, detail="Checkout is closed.")
        attempt.provider_status = "paid"
        attempt.provider_paid_at = datetime.now(UTC)

    return PaymentNotice(
        event_id=event_id,
        order_id=order.id,
        provider_session_id=attempt.provider_session_id,
        amount_paise=attempt.amount_paise,
        currency=attempt.currency,
    )


def signature(secret: str, timestamp: str, body: bytes) -> str:
    message = timestamp.encode("ascii") + b"." + body
    return hmac.digest(secret.encode(), message, "sha256").hex()


def signed_notice(notice: PaymentNotice, secret: str) -> tuple[bytes, dict[str, str]]:
    body = notice.model_dump_json().encode()
    timestamp = str(int(time()))
    return body, {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: signature(secret, timestamp, body),
    }


async def verified_notice(request: Request) -> PaymentNotice:
    try:
        secret = PaymentSettings().payment_webhook_secret.get_secret_value()
    except ValidationError as error:
        raise HTTPException(
            status_code=503, detail="Simulator webhook is unavailable."
        ) from error

    timestamp = request.headers.get(TIMESTAMP_HEADER, "")
    received_signature = request.headers.get(SIGNATURE_HEADER, "")
    if (
        not (
            1 <= len(timestamp) <= 12 and timestamp.isascii() and timestamp.isdecimal()
        )
        or len(received_signature) != 64
        or not received_signature.isascii()
        or abs(int(time()) - int(timestamp)) > MAX_SIGNATURE_AGE_SECONDS
    ):
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")

    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Webhook body is too large.")
        raw.extend(chunk)

    body = bytes(raw)
    expected_signature = signature(secret, timestamp, body)
    if not hmac.compare_digest(received_signature, expected_signature):
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")

    try:
        return PaymentNotice.model_validate_json(body)
    except ValidationError as error:
        raise HTTPException(
            status_code=400, detail="Invalid payment notice."
        ) from error


def record_event(session: Session, notice: PaymentNotice) -> WebhookReceipt:
    event_id = session.scalar(
        insert(PaymentEvent)
        .values(**notice.model_dump())
        .on_conflict_do_nothing(index_elements=["event_id"])
        .returning(PaymentEvent.event_id)
    )
    if event_id is None:
        saved = session.get_one(PaymentEvent, notice.event_id)
        if PaymentNotice.model_validate(saved) != notice:
            raise HTTPException(status_code=409, detail="Event ID is already in use.")
    return WebhookReceipt()


@router.post("/webhooks/simulator", status_code=202)
def receive_webhook(
    notice: Annotated[PaymentNotice, Depends(verified_notice)], session: SessionDep
) -> WebhookReceipt:
    return save_order_change(session, lambda: record_event(session, notice))


def finish_event(
    event: PaymentEvent,
    status: Literal["processed", "rejected"],
    reason: str | None = None,
) -> None:
    event.status = status
    event.last_error = reason
    event.processed_at = datetime.now(UTC)


def retry_event(event: PaymentEvent, reason: str) -> None:
    if event.attempts >= MAX_EVENT_ATTEMPTS:
        finish_event(event, "rejected", reason)
        return
    event.last_error = reason
    event.next_attempt_at = datetime.now(UTC) + timedelta(seconds=2**event.attempts)


def apply_event(session: Session, event: PaymentEvent) -> None:
    order = session.scalar(
        select(Order)
        .where(Order.id == event.order_id)
        .with_for_update()
        .options(selectinload(Order.items))
    )
    if order is None:
        retry_event(event, "Order is not available.")
        return

    attempt = session.get(PaymentAttempt, order.id)
    if attempt is None:
        retry_event(event, "Checkout is not available.")
        return

    if (
        attempt.provider_session_id != event.provider_session_id
        or attempt.amount_paise != event.amount_paise
        or attempt.currency != event.currency
        or order.total_paise != event.amount_paise
        or order.currency != event.currency
    ):
        finish_event(event, "rejected", "Payment details do not match the order.")
        return

    if attempt.provider_status == "open":
        retry_event(event, "Simulator payment is not confirmed.")
        return
    if attempt.provider_status != "paid":
        finish_event(event, "rejected", "Checkout is closed without payment.")
        return

    if order.status in {"paid", "fulfilled"}:
        finish_event(event, "processed")
        return
    if order.status != "pending_payment":
        finish_event(event, "rejected", "Order cannot transition to paid.")
        return

    products = lock_products(session, (item.product_id for item in order.items))
    for item in order.items:
        product = products[item.product_id]
        product.on_hand -= item.quantity
        product.reserved -= item.quantity
        session.add(
            InventoryMovement(
                order_id=order.id,
                product_id=product.id,
                kind="payment_confirmed",
                on_hand_delta=-item.quantity,
                reserved_delta=-item.quantity,
            )
        )

    order.status = "paid"
    order.paid_at = attempt.provider_paid_at
    enqueue_post_payment(session, order.id)
    finish_event(event, "processed")


def process_one_event(session: Session) -> bool:
    event = session.scalar(
        select(PaymentEvent)
        .where(
            PaymentEvent.status == "pending",
            PaymentEvent.next_attempt_at <= datetime.now(UTC),
        )
        .order_by(PaymentEvent.next_attempt_at, PaymentEvent.event_id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if event is None:
        return False

    event.attempts += 1
    apply_event(session, event)
    return True
