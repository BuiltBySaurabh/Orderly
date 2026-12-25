import argparse

from sqlalchemy.orm import Session

from app.db import get_engine
from app.orders import expire_one_order, set_order_lock_timeout


def main() -> None:
    parser = argparse.ArgumentParser(description="Release overdue local reservations.")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    if not 1 <= args.limit <= 1_000:
        parser.error("--limit must be between 1 and 1000.")

    expired = 0
    with Session(get_engine()) as session:
        for _ in range(args.limit):
            with session.begin():
                set_order_lock_timeout(session)
                found = expire_one_order(session)
            if not found:
                break
            expired += 1

    print(f"Expired reservations: {expired}")


if __name__ == "__main__":
    main()
