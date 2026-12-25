import argparse
import logging
from datetime import UTC, datetime
from time import sleep
from uuid import UUID

from celery import Celery
from celery.exceptions import SoftTimeLimitExceeded
from kombu.exceptions import OperationalError as BrokerError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import JobSettings
from app.db import get_engine
from app.documents import perform_job
from app.models import Order
from app.outbox import (
    Delivery,
    claim_due_job,
    complete_job,
    enqueue_post_payment,
    fail_job,
    release_failed_dispatch,
    replay_failed_job,
    start_job,
)

logger = logging.getLogger(__name__)
celery_app = Celery("orderly", broker=JobSettings().celery_broker_url)
celery_app.conf.update(
    accept_content=["json"],
    task_serializer="json",
    task_default_queue="orderly-jobs",
    task_ignore_result=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_soft_time_limit=20,
    task_time_limit=30,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    broker_transport_options={
        "visibility_timeout": 120,
        "socket_connect_timeout": 3,
        "socket_timeout": 5,
    },
)


@celery_app.task(name="orderly.run_outbox_job")
def execute_job(job_id: str, lease_token: str) -> None:
    delivery = Delivery(UUID(job_id), UUID(lease_token))
    with Session(get_engine()) as session, session.begin():
        work = start_job(session, delivery, datetime.now(UTC))
    if work is None:
        return

    try:
        storage_key = perform_job(work, JobSettings())
    except (
        LookupError,
        OSError,
        SQLAlchemyError,
        SoftTimeLimitExceeded,
        ValueError,
    ) as error:
        reason = type(error).__name__
        with Session(get_engine()) as session, session.begin():
            fail_job(session, work, reason)
        logger.warning("Job %s failed with %s", work.delivery.job_id, reason)
        return

    with Session(get_engine()) as session, session.begin():
        complete_job(session, work, storage_key=storage_key)


def dispatch_batch(limit: int) -> int:
    sent = 0
    for _ in range(limit):
        with Session(get_engine()) as session, session.begin():
            delivery = claim_due_job(session, datetime.now(UTC))
        if delivery is None:
            break

        try:
            execute_job.apply_async(
                args=[str(delivery.job_id), str(delivery.token)], retry=False
            )
        except (BrokerError, OSError):
            with Session(get_engine()) as session, session.begin():
                release_failed_dispatch(session, delivery)
            raise
        sent += 1
    return sent


def run_dispatcher(limit: int, *, once: bool) -> None:
    while True:
        try:
            sent = dispatch_batch(limit)
        except (BrokerError, OSError, SQLAlchemyError) as error:
            logger.warning("Dispatch paused: %s", type(error).__name__)
            if once:
                raise SystemExit(1) from None
            sleep(2)
            continue

        if sent or once:
            print(f"Jobs published: {sent}")
        if once:
            return
        if sent < limit:
            sleep(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Dispatch and recover Orderly jobs.")
    commands = parser.add_subparsers(dest="command", required=True)
    dispatch = commands.add_parser("dispatch")
    dispatch.add_argument("--limit", type=int, default=100)
    dispatch.add_argument("--once", action="store_true")
    replay = commands.add_parser("replay")
    replay.add_argument("job_id", type=UUID)
    backfill = commands.add_parser("enqueue-paid")
    backfill.add_argument("order_id", type=UUID)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)

    if args.command == "dispatch":
        if not 1 <= args.limit <= 1_000:
            parser.error("--limit must be between 1 and 1000.")
        try:
            run_dispatcher(args.limit, once=args.once)
        except KeyboardInterrupt:
            print("Job dispatcher stopped.")
        return

    with Session(get_engine()) as session, session.begin():
        if args.command == "replay":
            if not replay_failed_job(session, args.job_id):
                parser.exit(2, "That job does not exist or is not failed.\n")
        else:
            order = session.get(Order, args.order_id, with_for_update=True)
            if order is None or order.status not in {"paid", "fulfilled"}:
                parser.exit(2, "Choose an existing paid order.\n")
            enqueue_post_payment(session, order.id)
    print("Jobs queued.")


if __name__ == "__main__":
    main()
