from sqlite3 import SQLITE_CONSTRAINT_UNIQUE

from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .connections import ConnectionManager
from .models import Notification
from .schemas import BudgetThresholdReached, NotificationRead


def save_notification(engine: Engine, event: BudgetThresholdReached) -> NotificationRead | None:
    spent_eur = f"{event.spent_cents // 100}.{event.spent_cents % 100:02d}"
    limit_eur = f"{event.limit_cents // 100}.{event.limit_cents % 100:02d}"
    kind = "budget_warning" if event.threshold == 80 else "budget_limit_reached"
    message = (
        f"Your budget for {event.month} has reached {event.threshold}%. "
        f"Spent EUR {spent_eur} of EUR {limit_eur}."
    )
    with Session(engine) as db:
        notification = Notification(
            event_id=str(event.event_id),
            user_id=str(event.user_id),
            budget_id=str(event.budget_id),
            kind=kind,
            message=message,
        )
        db.add(notification)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            if getattr(exc.orig, "sqlite_errorcode", None) == SQLITE_CONSTRAINT_UNIQUE:
                return None
            raise
        db.refresh(notification)
        return NotificationRead.model_validate(notification)


async def process_budget_event(
    event: BudgetThresholdReached, engine: Engine, connections: ConnectionManager
) -> NotificationRead | None:
    notification = await run_in_threadpool(save_notification, engine, event)
    if notification is not None:
        await connections.send(
            notification.user_id,
            {"type": "notification", "notification": notification.model_dump(mode="json")},
        )
    return notification
