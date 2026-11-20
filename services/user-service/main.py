import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from sqlite3 import SQLITE_CONSTRAINT_UNIQUE
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import (
    create_access_token,
    get_current_user,
    hash_password,
    require_internal_secret,
    verify_password,
)
from database import Base, create_database_engine, get_db
from models import User
from schemas import AccessToken, LoginRequest, RegisterRequest, UserProfile


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    jwt_secret = os.getenv("JWT_SECRET")
    internal_secret = os.getenv("INTERNAL_SERVICE_SECRET")
    if not jwt_secret or not jwt_secret.strip():
        raise RuntimeError("Set JWT_SECRET before starting the User Service.")
    if not internal_secret or not internal_secret.strip():
        raise RuntimeError("Set INTERNAL_SERVICE_SECRET before starting the User Service.")

    engine = create_database_engine()
    try:
        Base.metadata.create_all(engine)
        app.state.database_engine = engine
        app.state.jwt_secret = jwt_secret
        app.state.internal_service_secret = internal_secret
        yield
    finally:
        engine.dispose()


app = FastAPI(title="SpendWise User Service", lifespan=lifespan)
DatabaseSession = Annotated[Session, Depends(get_db)]


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    # Validation errors can include submitted values, including plaintext passwords.
    errors = [
        {"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, content={"detail": errors})


@app.post("/auth/register", response_model=UserProfile, status_code=status.HTTP_201_CREATED)
def register(payload: RegisterRequest, db: DatabaseSession) -> User:
    user = User(
        email=payload.email,
        password_hash=hash_password(payload.password),
        display_name=payload.display_name,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if getattr(exc.orig, "sqlite_errorcode", None) == SQLITE_CONSTRAINT_UNIQUE:
            raise HTTPException(status.HTTP_409_CONFLICT, "Email is already registered.") from None
        raise

    db.refresh(user)
    return user


@app.post("/auth/login")
def login(payload: LoginRequest, request: Request, db: DatabaseSession) -> AccessToken:
    user = db.scalar(select(User).where(User.email == payload.email))
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password.")

    token = create_access_token(user.id, request.app.state.jwt_secret)
    return AccessToken(access_token=token)


@app.get("/users/me", response_model=UserProfile)
def read_profile(user: Annotated[User, Depends(get_current_user)]) -> User:
    return user


@app.get(
    "/internal/users/{user_id}",
    dependencies=[Depends(require_internal_secret)],
    include_in_schema=False,
)
def validate_user(user_id: str, db: DatabaseSession) -> dict[str, str]:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found.")
    return {"id": user.id}


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
