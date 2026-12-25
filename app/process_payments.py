import argparse
from time import sleep

from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.db import get_engine
from app.orders import set_order_lock_timeout
from app.payments import process_one_event


def process_batch(limit: int) -> int:
    processed = 0
    with Session(get_engine()) as session:
        for _ in range(limit):
            with session.begin():
                set_order_lock_timeout(session)
                found = process_one_event(session)
            if not found:
                break
            processed += 1
    return processed


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Reconcile local payment webhook events."
    )
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.limit <= 1_000:
        parser.error("--limit must be between 1 and 1000.")

    try:
        while True:
            try:
                processed = process_batch(args.limit)
            except DBAPIError as error:
                if getattr(error.orig, "sqlstate", None) not in {
                    "55P03",
                    "40P01",
                    "40001",
                }:
                    raise
                if not args.watch:
                    parser.exit(
                        2, "The processor hit database contention. Run it again.\n"
                    )
                print("Database contention. Retrying in two seconds.")
                sleep(2)
                continue
            if processed or not args.watch:
                print(f"Events examined: {processed}")
            if not args.watch:
                break
            if processed < args.limit:
                sleep(1)
    except KeyboardInterrupt:
        print("Payment processor stopped.")


if __name__ == "__main__":
    main()
