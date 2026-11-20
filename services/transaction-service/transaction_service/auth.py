from secrets import compare_digest
from typing import Annotated
from uuid import UUID

import httpx
import jwt
from fastapi import Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

bearer_scheme = HTTPBearer(auto_error=False)


def get_current_user_id(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> str:
    invalid_token = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="A valid Bearer access token is required.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None:
        raise invalid_token

    try:
        claims = jwt.decode(
            credentials.credentials,
            request.app.state.jwt_secret,
            algorithms=["HS256"],
            options={"require": ["sub", "exp"]},
        )
        return str(UUID(claims["sub"]))
    except (jwt.InvalidTokenError, ValueError):
        raise invalid_token from None


def verify_user_exists(request: Request, user_id: str) -> None:
    unavailable = HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="User Service is unavailable for user validation.",
    )
    try:
        response = request.app.state.user_service_client.get(
            f"/internal/users/{user_id}",
            headers={"X-Internal-Service-Secret": request.app.state.internal_service_secret},
        )
    except httpx.RequestError:
        raise unavailable from None

    if response.status_code == status.HTTP_404_NOT_FOUND:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="The account for this access token was not found.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if response.status_code != status.HTTP_200_OK:
        raise unavailable


def require_internal_secret(
    request: Request,
    secret: Annotated[str | None, Header(alias="X-Internal-Service-Secret")] = None,
) -> None:
    expected_secret = request.app.state.internal_service_secret
    if secret is None or not compare_digest(secret.encode(), expected_secret.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing internal service credentials.",
        )
