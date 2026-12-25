from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import Invoice, OutboxJob

DISPATCH_LEASE = timedelta(seconds=120)
WORK_LEASE = timedelta(seconds=60)
MAX_ATTEMPTS = 5


@dataclass(frozen=True)
class Delivery:
    job_id: UUID
    token: UUID


@dataclass(frozen=True)
class Work:
    delivery: Delivery
    order_id: UUID
    kind: str


def enqueue_post_payment(session: Session, order_id: UUID) -> None:
    session.execute(
        insert(OutboxJob)
        .values(
            [
                {"order_id": order_id, "kind": "invoice"},
                {"order_id": order_id, "kind": "confirmation"},
            ]
        )
        .on_conflict_do_nothing(index_elements=["order_id", "kind"])
    )


def clear_lease(job: OutboxJob) -> None:
    job.lease_token = None
    job.lease_expires_at = None


def claim_due_job(session: Session, now: datetime) -> Delivery | None:
    due = or_(
        and_(OutboxJob.status == "pending", OutboxJob.next_attempt_at <= now),
        and_(
            OutboxJob.status.in_(("dispatched", "running")),
            OutboxJob.lease_expires_at <= now,
        ),
    )
    query = (
        select(OutboxJob)
        .where(due)
        .order_by(OutboxJob.next_attempt_at, OutboxJob.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    while (job := session.scalar(query)) is not None:
        if job.attempts >= MAX_ATTEMPTS:
            job.status = "failed"
            job.last_error = "Worker lease expired on the final attempt."
            clear_lease(job)
            continue

        token = uuid4()
        job.status = "dispatched"
        job.lease_token = token
        job.lease_expires_at = now + DISPATCH_LEASE
        return Delivery(job.id, token)
    return None


def held_job(session: Session, delivery: Delivery, status: str) -> OutboxJob | None:
    return session.scalar(
        select(OutboxJob)
        .where(
            OutboxJob.id == delivery.job_id,
            OutboxJob.lease_token == delivery.token,
            OutboxJob.status == status,
        )
        .with_for_update()
    )


def release_failed_dispatch(session: Session, delivery: Delivery) -> None:
    job = held_job(session, delivery, "dispatched")
    if job is not None:
        job.status = "pending"
        job.last_error = "Broker publication failed."
        job.next_attempt_at = datetime.now(UTC) + timedelta(seconds=5)
        clear_lease(job)


def start_job(session: Session, delivery: Delivery, now: datetime) -> Work | None:
    job = held_job(session, delivery, "dispatched")
    if job is None or job.lease_expires_at is None or job.lease_expires_at <= now:
        return None

    job.status = "running"
    job.lease_expires_at = now + WORK_LEASE
    job.attempts += 1
    return Work(delivery, job.order_id, job.kind)


def complete_job(
    session: Session, work: Work, *, storage_key: str | None = None
) -> None:
    job = held_job(session, work.delivery, "running")
    if job is None:
        return

    if storage_key is not None:
        session.execute(
            insert(Invoice)
            .values(order_id=work.order_id, storage_key=storage_key)
            .on_conflict_do_nothing(index_elements=["order_id"])
        )
    job.status = "succeeded"
    job.completed_at = datetime.now(UTC)
    job.last_error = None
    clear_lease(job)


def fail_job(session: Session, work: Work, reason: str) -> None:
    job = held_job(session, work.delivery, "running")
    if job is None:
        return

    job.last_error = reason
    clear_lease(job)
    if job.attempts >= MAX_ATTEMPTS:
        job.status = "failed"
    else:
        job.status = "pending"
        jitter = uuid4().int % 5
        job.next_attempt_at = datetime.now(UTC) + timedelta(
            seconds=2**job.attempts + jitter
        )


def replay_failed_job(session: Session, job_id: UUID) -> bool:
    job = session.get(OutboxJob, job_id, with_for_update=True)
    if job is None or job.status != "failed":
        return False

    job.status = "pending"
    job.attempts = 0
    job.last_error = None
    job.next_attempt_at = datetime.now(UTC)
    return True
