import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
import aio_pika
from datetime import UTC
from uuid import UUID, NAMESPACE_URL, uuid5
import httpx
from anyio import from_thread
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from .schemas import MAX_SQLITE_INTEGER, TransactionSnapshot
from .spending import apply_transaction_event

logger = logging.getLogger(__name__)
ROUTING_KEYS = {
    "TransactionCreated": "transaction.created",
    "TransactionUpdated": "transaction.updated",
    "TransactionDeleted": "transaction.deleted",
    "BudgetThresholdReached": "budget.threshold_reached",
}


@asynccontextmanager
async def rabbitmq(app, handler=None, queue_name=None):
    app.state.event_exchange = None
    url = os.getenv("RABBITMQ_URL")
    if not url:
        logger.warning("RABBITMQ_URL is unset; RabbitMQ integration is disabled.")
        yield
        return

    connection = await aio_pika.connect_robust(url, timeout=5)
    consumer_task = None
    try:
        channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
        await channel.set_qos(prefetch_count=1)
        exchange = await channel.declare_exchange(
            os.getenv("RABBITMQ_EXCHANGE", "spendwise.events"),
            aio_pika.ExchangeType.TOPIC,
            durable=True,
        )
        budget_queue = await channel.declare_queue(
            os.getenv("RABBITMQ_BUDGET_QUEUE", "spendwise.budget"), durable=True
        )
        notification_queue = await channel.declare_queue(
            os.getenv("RABBITMQ_NOTIFICATION_QUEUE", "spendwise.notification"), durable=True
        )
        await budget_queue.bind(exchange, "transaction.*")
        await notification_queue.bind(exchange, "budget.threshold_reached")
        app.state.event_exchange = exchange
        queues = {"budget": budget_queue, "notification": notification_queue}
        if handler is not None:
            consumer_task = asyncio.create_task(consume(queues[queue_name], handler))
        yield
    finally:
        if consumer_task is not None:
            consumer_task.cancel()
            await asyncio.gather(consumer_task, return_exceptions=True)
        await connection.close()
        app.state.event_exchange = None


async def publish(exchange, event_name: str, payload: dict) -> None:
    await exchange.publish(
        aio_pika.Message(
            body=json.dumps(payload).encode(),
            type=event_name,
            message_id=payload["event_id"],
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        ),
        routing_key=ROUTING_KEYS[event_name],
        mandatory=True,
        timeout=5,
    )


async def consume(queue, handler) -> None:
    while True:
        try:
            async with queue.iterator() as messages:
                async for message in messages:
                    try:
                        await handler(message)
                    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                        logger.exception("Rejecting malformed event %s", message.message_id)
                        await message.reject(requeue=False)
                    except Exception:
                        logger.exception("Temporary processing failure for %s", message.message_id)
                        await asyncio.sleep(2)
                        await message.nack(requeue=True)
                    else:
                        await message.ack()
        except (
            aio_pika.exceptions.AMQPException,
            aio_pika.exceptions.ChannelInvalidStateError,
            ConnectionError,
        ):
            logger.exception("Consumer connection interrupted; waiting to resume.")
            await asyncio.sleep(2)


def get_existing_expenses(client, secret: str, user_id: str, category_id: str, month: str) -> int:
    unavailable = HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "Could not retrieve expenses from the Transaction Service.",
    )
    try:
        response = client.get(
            "/internal/expenses/total",
            params={"user_id": user_id, "category_id": category_id, "month": month},
            headers={"X-Internal-Service-Secret": secret},
        )
    except httpx.RequestError:
        raise unavailable from None
    if response.status_code == 404:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found.")
    if response.status_code != 200:
        raise unavailable
    try:
        total_cents = response.json()["total_cents"]
    except (ValueError, KeyError, TypeError):
        raise unavailable from None
    if type(total_cents) is not int or total_cents < 0:
        raise unavailable
    if total_cents > MAX_SQLITE_INTEGER:
        raise HTTPException(status.HTTP_409_CONFLICT, "Existing expenses exceed the supported range.")
    return total_cents


def parse_transaction_message(message):
    event_name = message.type
    if event_name not in ("TransactionCreated", "TransactionUpdated", "TransactionDeleted"):
        raise ValueError("Unsupported transaction event.")
    if message.routing_key != ROUTING_KEYS[event_name]:
        raise ValueError("Event type does not match its routing key.")
    payload = json.loads(message.body)
    event_id = UUID(payload["event_id"])
    user_id = UUID(payload["user_id"])
    UUID(payload["transaction_id"])
    previous = None
    current = None
    if event_name == "TransactionUpdated":
        previous = TransactionSnapshot.model_validate(
            {
                "category_id": payload["old_category_id"],
                "type": payload["old_type"],
                "amount_cents": payload["old_amount_cents"],
                "occurred_at": payload["old_occurred_at"],
            }
        )
        current = TransactionSnapshot.model_validate(
            {
                "category_id": payload["new_category_id"],
                "type": payload["new_type"],
                "amount_cents": payload["new_amount_cents"],
                "occurred_at": payload["new_occurred_at"],
            }
        )
    else:
        snapshot = TransactionSnapshot.model_validate(payload)
        if event_name == "TransactionCreated":
            current = snapshot
        else:
            previous = snapshot
    return event_id, user_id, previous, current


def reconcile_transaction_event(app, event_id, user_id, previous, current) -> None:
    totals = {}
    for snapshot in (previous, current):
        if snapshot is None or snapshot.type == "income":
            continue
        month = snapshot.occurred_at.astimezone(UTC).date().isoformat()[:7]
        category_id = str(snapshot.category_id)
        key = (category_id, month)
        if key in totals:
            continue
        try:
            totals[key] = get_existing_expenses(
                app.state.transaction_service_client,
                app.state.internal_service_secret,
                str(user_id),
                category_id,
                month,
            )
        except HTTPException as exc:
            if exc.status_code in (404, 409):
                raise ValueError("Event refers to an unavailable category or unsupported total.") from exc
            raise

    def publish_crossing(crossing):
        alert_id = uuid5(
            NAMESPACE_URL, f"spendwise:{event_id}:{crossing['budget_id']}:{crossing['threshold']}"
        )
        from_thread.run(
            publish,
            app.state.event_exchange,
            "BudgetThresholdReached",
            {"event_id": str(alert_id), **crossing},
        )

    with Session(app.state.database_engine) as db:
        apply_transaction_event(
            db, event_id, user_id, previous=previous, current=current,
            totals=totals, on_threshold=publish_crossing,
        )


async def handle_transaction_message(app, message) -> None:
    event_id, user_id, previous, current = parse_transaction_message(message)
    await run_in_threadpool(reconcile_transaction_event, app, event_id, user_id, previous, current)
