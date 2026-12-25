import argparse
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.catalog import ProductCreate, StockChange, adjust_stock, create_product
from app.db import get_engine


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage the local Orderly catalog.")
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create")
    create.add_argument("sku")
    create.add_argument("name")
    create.add_argument("price_paise", type=int)

    adjust = commands.add_parser("adjust")
    adjust.add_argument("product_id", type=UUID)
    adjust.add_argument("delta", type=int)
    adjust.add_argument("reason")
    adjust.add_argument("--request-id", type=UUID, required=True)

    args = parser.parse_args()

    try:
        with Session(get_engine()) as session, session.begin():
            if args.command == "create":
                product = create_product(
                    session,
                    ProductCreate(
                        sku=args.sku, name=args.name, price_paise=args.price_paise
                    ),
                )
                result = str(product.id)
            else:
                adjustment = adjust_stock(
                    session,
                    args.product_id,
                    StockChange(
                        request_id=args.request_id, delta=args.delta, reason=args.reason
                    ),
                )
                result = f"On hand after adjustment: {adjustment.on_hand_after}"
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    except IntegrityError:
        parser.exit(2, "Database rejected the change. Check for a duplicate SKU.\n")

    print(result)


if __name__ == "__main__":
    main()
