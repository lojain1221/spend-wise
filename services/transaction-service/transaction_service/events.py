import json
import logging
import os
from contextlib import asynccontextmanager
import aio_pika
from datetime import UTC
from uuid import uuid4
from anyio import from_thread
from fastapi import HTTPException, status

logger = logging.getLogger(__name__)
ROUTING_KEYS = {
    "TransactionCreated": "transaction.created",
    "TransactionUpdated": "transaction.updated",
    "TransactionDeleted": "transaction.deleted",
    "BudgetThresholdReached": "budget.threshold_reached",
}


@asynccontextmanager
async def rabbitmq(app):
    app.state.event_exchange = None
    url = os.getenv("RABBITMQ_URL")
    if not url:
        logger.warning("RABBITMQ_URL is unset; RabbitMQ integration is disabled.")
        yield
        return

    connection = await aio_pika.connect_robust(url, timeout=5)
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
        yield
    finally:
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






def transaction_values(transaction) -> dict:
    return {
        "category_id": transaction.category_id,
        "type": transaction.type,
        "amount_cents": transaction.amount_cents,
        "occurred_at": transaction.occurred_at.replace(tzinfo=UTC).isoformat(),
    }


def publish_transaction_event(request, event_name: str, payload: dict) -> None:
    exchange = request.app.state.event_exchange
    if exchange is None:
        return
    payload = {"event_id": str(uuid4()), **payload}
    try:
        from_thread.run(publish, exchange, event_name, payload)
    except Exception:
        logger.exception("Database change committed; publication failed for %s", payload["event_id"])
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": "Database change committed, but event publication failed. Check stored data before retrying.",
                "committed": True,
                "transaction_id": payload["transaction_id"],
                "event_id": payload["event_id"],
            },
        ) from None
