from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price_paise > 0", name="ck_products_positive_price"),
        CheckConstraint(
            "reserved >= 0 AND reserved <= on_hand",
            name="ck_products_valid_stock",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    sku: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    price_paise: Mapped[int]
    on_hand: Mapped[int] = mapped_column(server_default=text("0"))
    reserved: Mapped[int] = mapped_column(server_default=text("0"))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class StockAdjustment(Base):
    __tablename__ = "stock_adjustments"
    __table_args__ = (
        CheckConstraint("delta <> 0", name="ck_stock_adjustments_nonzero_delta"),
        CheckConstraint(
            "on_hand_after >= 0", name="ck_stock_adjustments_nonnegative_stock"
        ),
    )

    product_id: Mapped[UUID] = mapped_column(
        ForeignKey("products.id"), primary_key=True
    )
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    delta: Mapped[int]
    reason: Mapped[str] = mapped_column(String(200))
    on_hand_after: Mapped[int]
    actor_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", name="fk_stock_adjustments_actor_id_users")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('customer', 'admin')", name="ck_users_role"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16), server_default=text("'customer'"))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending_payment', 'paid', 'cancelled', 'expired', 'fulfilled')",
            name="ck_orders_status",
        ),
        CheckConstraint("currency = 'INR'", name="ck_orders_currency"),
        CheckConstraint("total_paise > 0", name="ck_orders_positive_total"),
        Index("ix_orders_customer_created_id", "customer_id", "created_at", "id"),
        Index(
            "ix_orders_pending_expiry",
            "reservation_expires_at",
            "id",
            postgresql_where=text("status = 'pending_payment'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    customer_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(
        String(20), server_default=text("'pending_payment'")
    )
    currency: Mapped[str] = mapped_column(String(3), server_default=text("'INR'"))
    total_paise: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reservation_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    items: Mapped[list["OrderItem"]] = relationship(
        lazy="raise", order_by="OrderItem.product_id"
    )


class OrderItem(Base):
    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_order_items_positive_quantity"),
        CheckConstraint("unit_price_paise > 0", name="ck_order_items_positive_price"),
    )

    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id"), primary_key=True)
    product_id: Mapped[UUID] = mapped_column(
        ForeignKey("products.id"), primary_key=True
    )
    sku: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    unit_price_paise: Mapped[int]
    quantity: Mapped[int]


class OrderRequest(Base):
    __tablename__ = "order_requests"
    __table_args__ = (UniqueConstraint("order_id", name="uq_order_requests_order_id"),)

    customer_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[UUID] = mapped_column(
        ForeignKey("orders.id", deferrable=True, initially="DEFERRED")
    )
    response_body: Mapped[dict[str, object] | None] = mapped_column(JSONB)


class InventoryMovement(Base):
    __tablename__ = "inventory_movements"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('reserved', 'cancelled', 'expired', 'payment_confirmed')",
            name="ck_inventory_movements_kind",
        ),
        CheckConstraint(
            "reserved_delta <> 0 OR on_hand_delta <> 0",
            name="ck_inventory_movements_nonzero",
        ),
        UniqueConstraint(
            "order_id",
            "product_id",
            "kind",
            name="uq_inventory_movement_order_product_kind",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id"))
    product_id: Mapped[UUID] = mapped_column(ForeignKey("products.id"))
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    kind: Mapped[str] = mapped_column(String(24))
    reserved_delta: Mapped[int]
    on_hand_delta: Mapped[int] = mapped_column(server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class PaymentAttempt(Base):
    __tablename__ = "payment_attempts"
    __table_args__ = (
        CheckConstraint("amount_paise > 0", name="ck_payment_attempts_amount"),
        CheckConstraint("currency = 'INR'", name="ck_payment_attempts_currency"),
        CheckConstraint(
            "provider_status IN ('open', 'paid', 'closed')",
            name="ck_payment_attempts_provider_status",
        ),
        CheckConstraint(
            "(provider_status = 'paid') = (provider_paid_at IS NOT NULL)",
            name="ck_payment_attempts_provider_paid_at",
        ),
    )

    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id"), primary_key=True)
    provider_session_id: Mapped[UUID] = mapped_column(unique=True, default=uuid4)
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    provider_status: Mapped[str] = mapped_column(
        String(16), server_default=text("'open'")
    )
    provider_paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class PaymentEvent(Base):
    __tablename__ = "payment_events"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'processed', 'rejected')",
            name="ck_payment_events_status",
        ),
        CheckConstraint("amount_paise > 0", name="ck_payment_events_amount"),
        Index(
            "ix_payment_events_pending",
            "next_attempt_at",
            "event_id",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    event_id: Mapped[UUID] = mapped_column(primary_key=True)
    order_id: Mapped[UUID]
    provider_session_id: Mapped[UUID]
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(16), server_default=text("'pending'"))
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(String(240))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OutboxJob(Base):
    __tablename__ = "outbox_jobs"
    __table_args__ = (
        UniqueConstraint("order_id", "kind", name="uq_outbox_jobs_order_kind"),
        CheckConstraint(
            "kind IN ('invoice', 'confirmation')", name="ck_outbox_jobs_kind"
        ),
        CheckConstraint(
            "status IN ('pending', 'dispatched', 'running', 'succeeded', 'failed')",
            name="ck_outbox_jobs_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_outbox_jobs_attempts"),
        CheckConstraint(
            "(status IN ('dispatched', 'running') AND lease_token IS NOT NULL "
            "AND lease_expires_at IS NOT NULL) OR "
            "(status NOT IN ('dispatched', 'running') AND lease_token IS NULL "
            "AND lease_expires_at IS NULL)",
            name="ck_outbox_jobs_lease",
        ),
        Index(
            "ix_outbox_jobs_pending",
            "next_attempt_at",
            "id",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_outbox_jobs_active_lease",
            "lease_expires_at",
            "id",
            postgresql_where=text("status IN ('dispatched', 'running')"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id"))
    kind: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(16), server_default=text("'pending'"))
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    lease_token: Mapped[UUID | None]
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_error: Mapped[str | None] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Invoice(Base):
    __tablename__ = "invoices"

    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id"), primary_key=True)
    storage_key: Mapped[str] = mapped_column(String(64), unique=True)
    generated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
