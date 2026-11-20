from collections.abc import Callable
from datetime import UTC
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from .models import Budget, ProcessedEvent
from .schemas import MAX_SQLITE_INTEGER, TransactionSnapshot


def spending_percentage(spent_cents: int, limit_cents: int) -> float:
    return spent_cents * 100 / limit_cents


def crossed_threshold(previous_cents: int, current_cents: int, limit_cents: int) -> int | None:
    for threshold in (100, 80):
        if previous_cents * 100 < limit_cents * threshold <= current_cents * 100:
            return threshold
    return None


def update_budget_spending(budget: Budget, change_cents: int) -> int | None:
    previous_cents = budget.spent_cents
    current_cents = previous_cents + change_cents
    if not 0 <= current_cents <= MAX_SQLITE_INTEGER:
        raise ValueError("Budget spending would be outside the supported range.")

    budget.spent_cents = current_cents
    return crossed_threshold(previous_cents, current_cents, budget.limit_cents)


def apply_transaction_event(
    db: Session,
    event_id: UUID,
    user_id: UUID,
    *,
    previous: TransactionSnapshot | None = None,
    current: TransactionSnapshot | None = None,
    totals: dict[tuple[str, str], int] | None = None,
    on_threshold: Callable[[dict], None] | None = None,
) -> list[dict[str, str | int]]:
    """Apply one event in a fresh session and return any upward threshold crossings."""
    if previous is None and current is None:
        raise ValueError("A transaction event needs a previous or current value.")

    # Combine both sides before checking thresholds for a category and month.
    changes: dict[tuple[str, str], int] = {}
    for snapshot, direction in ((previous, -1), (current, 1)):
        if snapshot is None or snapshot.type == "income":
            continue
        month = snapshot.occurred_at.astimezone(UTC).date().isoformat()[:7]
        key = (str(snapshot.category_id), month)
        changes[key] = changes.get(key, 0) + direction * snapshot.amount_cents

    crossings: list[dict[str, str | int]] = []
    with db.begin():
        mark_processed = (
            insert(ProcessedEvent)
            .values(event_id=str(event_id))
            .on_conflict_do_nothing(index_elements=[ProcessedEvent.event_id])
        )
        if db.execute(mark_processed).rowcount == 0:
            return crossings

        for (category_id, month), change_cents in changes.items():
            if change_cents == 0 and totals is None:
                continue
            budget = db.scalar(
                select(Budget).where(
                    Budget.user_id == str(user_id),
                    Budget.category_id == category_id,
                    Budget.month == month,
                )
            )
            if budget is None:
                continue

            if totals is not None:
                change_cents = totals[(category_id, month)] - budget.spent_cents
            threshold = update_budget_spending(budget, change_cents)
            if threshold is not None:
                crossings.append(
                    {
                        "budget_id": budget.id,
                        "user_id": budget.user_id,
                        "month": budget.month,
                        "threshold": threshold,
                        "spent_cents": budget.spent_cents,
                        "limit_cents": budget.limit_cents,
                    }
                )

        if on_threshold is not None:
            for crossing in crossings:
                on_threshold(crossing)

    return crossings
