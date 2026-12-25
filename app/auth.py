from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pwdlib import PasswordHash
from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import AuthSettings
from app.db import SessionDep
from app.models import User

router = APIRouter(prefix="/v1/auth", tags=["identity"])
bearer = HTTPBearer(auto_error=False)
password_hash = PasswordHash.recommended()
DUMMY_HASH = password_hash.hash("unused-password-for-timing")
TOKEN_ISSUER = "orderly"
TOKEN_AUDIENCE = "orderly-api"
TOKEN_LIFETIME = timedelta(minutes=15)
Role = Literal["customer", "admin"]


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: SecretStr = Field(min_length=15, max_length=128)


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: SecretStr = Field(min_length=1, max_length=128)


class AccountRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: EmailStr
    role: Role


class AccessToken(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"


def auth_settings() -> AuthSettings:
    try:
        return AuthSettings()
    except ValidationError as error:
        raise HTTPException(
            status_code=503, detail="Authentication is unavailable."
        ) from error


AuthConfig = Annotated[AuthSettings, Depends(auth_settings)]


def create_user(
    session: Session, registration: Registration, *, role: Role = "customer"
) -> User | None:
    statement = (
        insert(User)
        .values(
            email=registration.email.lower(),
            password_hash=password_hash.hash(registration.password.get_secret_value()),
            role=role,
        )
        .on_conflict_do_nothing(index_elements=[User.email])
        .returning(User)
    )
    return session.scalar(statement)


def unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Invalid credentials.",
        headers={"WWW-Authenticate": "Bearer"},
    )


@router.post("/register", status_code=201)
def register(data: Registration, session: SessionDep) -> AccountRead:
    user = create_user(session, data)
    if user is None:
        raise HTTPException(status_code=409, detail="Email is already registered.")

    result = AccountRead.model_validate(user)
    session.commit()
    return result


@router.post("/login")
def login(data: Login, session: SessionDep, settings: AuthConfig) -> AccessToken:
    user = session.scalar(select(User).where(User.email == data.email.lower()))
    stored_hash = user.password_hash if user is not None else DUMMY_HASH
    password_ok = password_hash.verify(data.password.get_secret_value(), stored_hash)
    if not password_ok or user is None or not user.is_active:
        raise unauthorized()

    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": str(user.id),
            "iss": TOKEN_ISSUER,
            "aud": TOKEN_AUDIENCE,
            "iat": now,
            "exp": now + TOKEN_LIFETIME,
        },
        settings.auth_jwt_secret.get_secret_value(),
        algorithm="HS256",
    )
    return AccessToken(access_token=token)


def current_user(
    session: SessionDep,
    settings: AuthConfig,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> User:
    if credentials is None:
        raise unauthorized()

    try:
        claims = jwt.decode(
            credentials.credentials,
            settings.auth_jwt_secret.get_secret_value(),
            algorithms=["HS256"],
            issuer=TOKEN_ISSUER,
            audience=TOKEN_AUDIENCE,
            options={"require": ["sub", "iss", "aud", "iat", "exp"]},
        )
        user_id = UUID(claims["sub"])
    except (jwt.InvalidTokenError, ValueError) as error:
        raise unauthorized() from error

    user = session.get(User, user_id)
    if user is None or not user.is_active:
        raise unauthorized()
    return user


CurrentUser = Annotated[User, Depends(current_user)]


@router.get("/me")
def me(user: CurrentUser) -> AccountRead:
    return AccountRead.model_validate(user)


def require_admin(user: CurrentUser) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required.")
    return user


AdminUser = Annotated[User, Depends(require_admin)]
