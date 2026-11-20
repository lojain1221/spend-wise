import os
from collections.abc import Iterator
from pathlib import Path
from sqlite3 import Connection

from fastapi import Request
from sqlalchemy import URL, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session


class Base(DeclarativeBase):
    pass


def create_database_engine() -> Engine:
    default_path = Path(__file__).resolve().parents[1] / "transactions.db"
    database_path = os.getenv("TRANSACTION_DB_PATH") or str(default_path)
    engine = create_engine(URL.create("sqlite", database=database_path))

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection: Connection, _connection_record: object) -> None:
        connection.execute("PRAGMA foreign_keys = ON").close()

    return engine


def get_db(request: Request) -> Iterator[Session]:
    with Session(request.app.state.database_engine) as session:
        yield session
