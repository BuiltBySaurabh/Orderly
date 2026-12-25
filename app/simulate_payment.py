import argparse
from contextlib import closing
from http.client import HTTPConnection
from http.client import HTTPException as HTTPClientError
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.config import PaymentSettings
from app.db import get_engine
from app.orders import set_order_lock_timeout
from app.payments import WEBHOOK_PATH, signed_notice, simulator_mark_paid


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Confirm payment in the local simulator."
    )
    parser.add_argument("order_id", type=UUID)
    parser.add_argument("--event-id", type=UUID)
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535.")

    try:
        secret = PaymentSettings().payment_webhook_secret.get_secret_value()
    except ValidationError:
        parser.exit(2, "Set PAYMENT_WEBHOOK_SECRET in .env.\n")

    try:
        with Session(get_engine()) as session, session.begin():
            set_order_lock_timeout(session)
            notice = simulator_mark_paid(
                session, args.order_id, args.event_id or uuid4()
            )
    except HTTPException as error:
        parser.exit(2, f"{error.detail}\n")

    body, headers = signed_notice(notice, secret)
    try:
        with closing(HTTPConnection("127.0.0.1", args.port, timeout=5)) as connection:
            connection.request("POST", WEBHOOK_PATH, body=body, headers=headers)
            with connection.getresponse() as response:
                if response.status != 202:
                    raise HTTPClientError(
                        f"Unexpected webhook HTTP status {response.status}."
                    )
                print(
                    f"Webhook returned HTTP {response.status}. Event ID: {notice.event_id}"
                )
    except (OSError, HTTPClientError) as error:
        parser.exit(
            2,
            f"Payment saved by the simulator. Retry delivery with --event-id {notice.event_id}.\n"
            f"Webhook request failed: {error}\n",
        )


if __name__ == "__main__":
    main()
