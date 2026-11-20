import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from typing import Annotated
from uuid import UUID

import jwt
from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .auth import decode_user_id, get_current_user_id
from .connections import ConnectionManager
from .database import Base, create_database_engine, get_db
from .models import Notification
from .events import handle_budget_message, rabbitmq
from .schemas import NotificationRead, WebSocketAuth


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    jwt_secret = os.getenv("JWT_SECRET")
    if not jwt_secret or not jwt_secret.strip():
        raise RuntimeError("Set JWT_SECRET before starting the Notification Service.")

    engine = create_database_engine()
    try:
        Base.metadata.create_all(engine)
        app.state.database_engine = engine
        app.state.jwt_secret = jwt_secret
        app.state.connections = ConnectionManager()
        async with rabbitmq(app, partial(handle_budget_message, app), "notification"):
            yield
    finally:
        engine.dispose()


app = FastAPI(title="SpendWise Notification Service", lifespan=lifespan)
DatabaseSession = Annotated[Session, Depends(get_db)]
CurrentUserId = Annotated[str, Depends(get_current_user_id)]


@app.get("/notifications", response_model=list[NotificationRead])
def list_notifications(user_id: CurrentUserId, db: DatabaseSession) -> list[Notification]:
    query = (
        select(Notification)
        .where(Notification.user_id == user_id)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
    )
    return list(db.scalars(query))


@app.patch("/notifications/{notification_id}/read", response_model=NotificationRead)
def mark_notification_read(
    notification_id: UUID, user_id: CurrentUserId, db: DatabaseSession
) -> Notification:
    db.execute(
        update(Notification)
        .where(
            Notification.id == str(notification_id),
            Notification.user_id == user_id,
            Notification.read_at.is_(None),
        )
        .values(read_at=datetime.now(UTC))
    )
    db.commit()
    notification = db.scalar(
        select(Notification).where(
            Notification.id == str(notification_id), Notification.user_id == user_id
        )
    )
    if notification is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Notification not found.")
    return notification


@app.websocket("/ws/notifications")
async def websocket_notifications(websocket: WebSocket) -> None:
    await websocket.accept()
    try:
        auth_message = await asyncio.wait_for(websocket.receive_json(), timeout=10.0)
        credentials = WebSocketAuth.model_validate(auth_message)
        user_id = decode_user_id(credentials.token, websocket.app.state.jwt_secret)
    except WebSocketDisconnect:
        return
    except (ValueError, KeyError, jwt.InvalidTokenError, TimeoutError):
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION, reason="Valid authentication required."
        )
        return

    connections = websocket.app.state.connections
    lock = connections.connect(user_id, websocket)
    try:
        async with lock:
            await websocket.send_json({"type": "authenticated"})
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
    except WebSocketDisconnect:
        pass
    finally:
        connections.disconnect(user_id, websocket)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
