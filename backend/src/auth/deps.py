from datetime import datetime, timedelta, timezone
import os
from typing import Callable
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from db.models import User, UserRole
from db.session import get_db


ALGORITHM = "HS256"
ACCESS_TOKEN_TTL = timedelta(minutes=15)
oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="/api/v1/auth/login",
    auto_error=False,
)

PUBLIC_PATHS = {
    "/api/v1/health",
    "/health",
    "/api/health",
    "/api/v1/auth/login",
    "/api/v1/auth/invitations/accept",
}


def _jwt_secret() -> str:
    secret = os.environ.get("JWT_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is not configured",
        )
    return secret


def create_access_token(subject: UUID | str, secret: str | None = None) -> str:
    now = datetime.now(timezone.utc)
    key = secret if secret is not None else _jwt_secret()
    if len(key.encode("utf-8")) < 32:
        raise ValueError("JWT secret must be at least 32 bytes")
    return jwt.encode(
        {"sub": str(subject), "iat": now, "exp": now + ACCESS_TOKEN_TTL},
        key,
        algorithm=ALGORITHM,
    )


def optional_current_user(
    token: str | None = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> User | None:
    if token is None:
        return None
    try:
        claims = jwt.decode(
            token,
            _jwt_secret(),
            algorithms=[ALGORITHM],
            options={"require": ["sub", "iat", "exp"]},
        )
        user_id = UUID(claims["sub"])
    except (jwt.InvalidTokenError, ValueError, TypeError) as error:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from error

    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unknown or disabled user",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def current_user(user: User | None = Depends(optional_current_user)) -> User:
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def require_authenticated_route(
    request: Request,
    user: User | None = Depends(optional_current_user),
) -> None:
    if request.url.path in PUBLIC_PATHS:
        return
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )


def require_role(*roles: UserRole) -> Callable:
    def check_role(user: User = Depends(current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient role",
            )
        return user

    return check_role


REVIEWER_OR_ADMIN = (UserRole.reviewer, UserRole.admin)
ALL_ROLES = (UserRole.admin, UserRole.reviewer, UserRole.auditor)
