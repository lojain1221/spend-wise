import os
from calendar import monthrange
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from sqlite3 import SQLITE_CONSTRAINT_UNIQUE
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .auth import get_current_user_id, require_internal_secret, verify_user_exists
from .database import Base, create_database_engine, get_db
from .models import Category, Transaction
from .events import publish_transaction_event, rabbitmq, transaction_values
from .schemas import CategoryCreate, CategoryRead, TransactionRead, TransactionWrite


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    jwt_secret = os.getenv("JWT_SECRET")
    internal_secret = os.getenv("INTERNAL_SERVICE_SECRET")
    if not jwt_secret or not jwt_secret.strip():
        raise RuntimeError("Set JWT_SECRET before starting the Transaction Service.")
    if not internal_secret or not internal_secret.strip():
        raise RuntimeError("Set INTERNAL_SERVICE_SECRET before starting the Transaction Service.")

    user_service_url = os.getenv("USER_SERVICE_URL") or "http://127.0.0.1:8001"
    engine = create_database_engine()
    try:
        Base.metadata.create_all(engine)
        app.state.database_engine = engine
        app.state.jwt_secret = jwt_secret
        app.state.internal_service_secret = internal_secret
        with httpx.Client(base_url=user_service_url, timeout=5.0, trust_env=False) as client:
            app.state.user_service_client = client
            async with rabbitmq(app):
                yield
    finally:
        engine.dispose()


app = FastAPI(title="SpendWise Transaction Service", lifespan=lifespan)
DatabaseSession = Annotated[Session, Depends(get_db)]
CurrentUserId = Annotated[str, Depends(get_current_user_id)]


def require_owned_category(db: Session, user_id: str, category_id: str) -> None:
    owned_category_id = db.scalar(
        select(Category.id).where(Category.id == category_id, Category.user_id == user_id)
    )
    if owned_category_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found.")


def get_owned_transaction(db: Session, user_id: str, transaction_id: str) -> Transaction:
    transaction = db.scalar(
        select(Transaction).where(Transaction.id == transaction_id, Transaction.user_id == user_id)
    )
    if transaction is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Transaction not found.")
    return transaction


@app.get("/categories", response_model=list[CategoryRead])
def list_categories(user_id: CurrentUserId, db: DatabaseSession) -> list[Category]:
    return list(db.scalars(select(Category).where(Category.user_id == user_id).order_by(Category.name)))


@app.post("/categories", response_model=CategoryRead, status_code=status.HTTP_201_CREATED)
def create_category(payload: CategoryCreate, user_id: CurrentUserId, db: DatabaseSession) -> Category:
    category = Category(user_id=user_id, name=payload.name)
    db.add(category)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if getattr(exc.orig, "sqlite_errorcode", None) == SQLITE_CONSTRAINT_UNIQUE:
            raise HTTPException(status.HTTP_409_CONFLICT, "Category name already exists.") from None
        raise

    db.refresh(category)
    return category


@app.get("/transactions", response_model=list[TransactionRead])
def list_transactions(user_id: CurrentUserId, db: DatabaseSession) -> list[Transaction]:
    query = (
        select(Transaction)
        .where(Transaction.user_id == user_id)
        .order_by(Transaction.occurred_at.desc(), Transaction.id)
    )
    return list(db.scalars(query))


@app.post("/transactions", response_model=TransactionRead, status_code=status.HTTP_201_CREATED)
def create_transaction(
    payload: TransactionWrite, request: Request, user_id: CurrentUserId, db: DatabaseSession
) -> Transaction:
    verify_user_exists(request, user_id)
    category_id = str(payload.category_id)
    require_owned_category(db, user_id, category_id)
    transaction = Transaction(
        user_id=user_id,
        category_id=category_id,
        type=payload.type,
        amount_cents=payload.amount_cents,
        occurred_at=payload.occurred_at,
        note=payload.note,
    )
    db.add(transaction)
    db.commit()
    db.refresh(transaction)
    publish_transaction_event(
        request, "TransactionCreated",
        {"transaction_id": transaction.id, "user_id": user_id, **transaction_values(transaction)},
    )
    return transaction


@app.put("/transactions/{transaction_id}", response_model=TransactionRead)
def update_transaction(
    transaction_id: UUID, payload: TransactionWrite, request: Request,
    user_id: CurrentUserId, db: DatabaseSession
) -> Transaction:
    transaction = get_owned_transaction(db, user_id, str(transaction_id))
    previous = transaction_values(transaction)
    category_id = str(payload.category_id)
    require_owned_category(db, user_id, category_id)
    transaction.category_id = category_id
    transaction.type = payload.type
    transaction.amount_cents = payload.amount_cents
    transaction.occurred_at = payload.occurred_at
    transaction.note = payload.note
    db.commit()
    db.refresh(transaction)
    current = transaction_values(transaction)
    publish_transaction_event(
        request, "TransactionUpdated",
        {
            "transaction_id": transaction.id, "user_id": user_id,
            **{f"old_{name}": value for name, value in previous.items()},
            **{f"new_{name}": value for name, value in current.items()},
        },
    )
    return transaction


@app.delete("/transactions/{transaction_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_transaction(
    transaction_id: UUID, request: Request, user_id: CurrentUserId, db: DatabaseSession
) -> None:
    transaction = get_owned_transaction(db, user_id, str(transaction_id))
    previous = transaction_values(transaction)
    db.delete(transaction)
    db.commit()
    publish_transaction_event(
        request, "TransactionDeleted",
        {"transaction_id": str(transaction_id), "user_id": user_id, **previous},
    )


@app.get(
    "/internal/expenses/total",
    dependencies=[Depends(require_internal_secret)],
    include_in_schema=False,
)
def monthly_expense_total(
    user_id: UUID,
    category_id: UUID,
    month: Annotated[str, Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")],
    db: DatabaseSession,
) -> dict[str, int]:
    try:
        first_moment = datetime.strptime(month, "%Y-%m")
    except ValueError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Month must be a valid YYYY-MM."
        ) from None

    last_day = monthrange(first_moment.year, first_moment.month)[1]
    last_moment = first_moment.replace(day=last_day, hour=23, minute=59, second=59, microsecond=999999)

    require_owned_category(db, str(user_id), str(category_id))
    amounts = db.scalars(
        select(Transaction.amount_cents).where(
            Transaction.user_id == str(user_id),
            Transaction.category_id == str(category_id),
            Transaction.type == "expense",
            Transaction.occurred_at >= first_moment,
            Transaction.occurred_at <= last_moment,
        )
    )
    return {"total_cents": sum(amounts)}


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
