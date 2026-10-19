"""Create the first administrator interactively without storing credentials in SQL."""

from getpass import getpass

from argon2 import PasswordHasher
from sqlalchemy import select

from db.models import User, UserRole
from db.session import SessionLocal


def main() -> None:
    email = input("Administrator email: ").strip()
    display_name = input("Administrator display name: ").strip()
    password = getpass("Administrator password (minimum 12 characters): ")
    if not email or not display_name or len(display_name) > 120:
        raise SystemExit("Email and a display name of 1-120 characters are required.")
    if len(password) < 12:
        raise SystemExit("Administrator password must be at least 12 characters.")

    with SessionLocal() as db:
        existing = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
        if existing is not None:
            raise SystemExit("A user with that email already exists; no changes were made.")
        db.add(
            User(
                email=email,
                display_name=display_name,
                password_hash=PasswordHasher().hash(password),
                role=UserRole.admin,
                is_active=True,
                email_verified=True,
            )
        )
        db.commit()
    print(f"Administrator account created for {email}.")


if __name__ == "__main__":
    main()
