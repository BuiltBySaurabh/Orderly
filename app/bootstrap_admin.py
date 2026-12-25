import argparse
from getpass import getpass

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.auth import Registration, create_user
from app.db import get_engine


def main() -> None:
    parser = argparse.ArgumentParser(description="Create an Orderly administrator.")
    parser.add_argument("email")
    args = parser.parse_args()

    password = getpass("New admin password: ")
    if password != getpass("Confirm password: "):
        parser.exit(2, "Passwords must match.\n")

    try:
        registration = Registration(email=args.email, password=password)
    except ValidationError:
        parser.exit(
            2, "Use a valid email and a password between 15 and 128 characters.\n"
        )

    with Session(get_engine()) as session, session.begin():
        user = create_user(session, registration, role="admin")
        if user is None:
            parser.exit(2, "An account already uses that email.\n")
        email = user.email

    print(f"Created administrator {email}.")


if __name__ == "__main__":
    main()
