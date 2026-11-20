import os
from collections.abc import Iterator
from pathlib import Path

from fastapi import Request
from sqlalchemy import URL, create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session


class Base(DeclarativeBase):
    pass


def create_database_engine() -> Engine:
    default_path = Path(__file__).resolve().parents[1] / "notifications.db"
    database_path = os.getenv("NOTIFICATION_DB_PATH") or str(default_path)
    return create_engine(URL.create("sqlite", database=database_path))


def get_db(request: Request) -> Iterator[Session]:
    with Session(request.app.state.database_engine) as session:
        yield session
