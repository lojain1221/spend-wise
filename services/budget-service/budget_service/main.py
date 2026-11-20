import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from sqlite3 import SQLITE_CONSTRAINT_UNIQUE
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .auth import get_current_user_id
from .database import Base, create_database_engine, get_db
from .models import Budget
from .schemas import BudgetCreate, BudgetRead, Month
from .events import get_existing_expenses, handle_transaction_message, rabbitmq


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    jwt_secret = os.getenv("JWT_SECRET")
    internal_secret = os.getenv("INTERNAL_SERVICE_SECRET")
    if not jwt_secret or not jwt_secret.strip():
        raise RuntimeError("Set JWT_SECRET before starting the Budget Service.")
    if not internal_secret or not internal_secret.strip():
        raise RuntimeError("Set INTERNAL_SERVICE_SECRET before starting the Budget Service.")

    transaction_service_url = os.getenv("TRANSACTION_SERVICE_URL") or "http://127.0.0.1:8002"
    engine = create_database_engine()
    try:
        Base.metadata.create_all(engine)
        app.state.database_engine = engine
        app.state.jwt_secret = jwt_secret
        app.state.internal_service_secret = internal_secret
        with httpx.Client(base_url=transaction_service_url, timeout=5.0, trust_env=False) as client:
            app.state.transaction_service_client = client
            async with rabbitmq(app, partial(handle_transaction_message, app), "budget"):
                yield
    finally:
        engine.dispose()


app = FastAPI(title="SpendWise Budget Service", lifespan=lifespan)
DatabaseSession = Annotated[Session, Depends(get_db)]
CurrentUserId = Annotated[str, Depends(get_current_user_id)]


@app.post("/budgets", response_model=BudgetRead, status_code=status.HTTP_201_CREATED)
def create_budget(
    payload: BudgetCreate, request: Request, user_id: CurrentUserId, db: DatabaseSession
) -> Budget:
    category_id = str(payload.category_id)
    duplicate_budget = HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="A budget already exists for this category and month.",
    )
    with db.begin():
        existing_budget_id = db.scalar(
            select(Budget.id).where(
                Budget.user_id == user_id,
                Budget.category_id == category_id,
                Budget.month == payload.month,
            )
        )
    if existing_budget_id is not None:
        raise duplicate_budget

    spent_cents = get_existing_expenses(
        request.app.state.transaction_service_client,
        request.app.state.internal_service_secret,
        user_id, category_id, payload.month,
    )
    budget = Budget(
        user_id=user_id,
        category_id=category_id,
        month=payload.month,
        limit_cents=payload.limit_cents,
        spent_cents=spent_cents,
    )
    db.add(budget)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if getattr(exc.orig, "sqlite_errorcode", None) == SQLITE_CONSTRAINT_UNIQUE:
            raise duplicate_budget from None
        raise

    db.refresh(budget)
    return budget


@app.get("/budgets", response_model=list[BudgetRead])
def list_budgets(
    user_id: CurrentUserId, db: DatabaseSession, month: Month | None = None
) -> list[Budget]:
    query = select(Budget).where(Budget.user_id == user_id)
    if month is not None:
        query = query.where(Budget.month == month)
    return list(db.scalars(query.order_by(Budget.month.desc(), Budget.category_id)))


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
