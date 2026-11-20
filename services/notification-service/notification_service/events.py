import asyncio
import logging
import os
from contextlib import asynccontextmanager
import aio_pika
from .processing import process_budget_event
from .schemas import BudgetThresholdReached

logger = logging.getLogger(__name__)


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



async def handle_budget_message(app, message) -> None:
    if message.routing_key != "budget.threshold_reached" or message.type != "BudgetThresholdReached":
        raise ValueError("Unsupported notification event.")
    event = BudgetThresholdReached.model_validate_json(message.body)
    await process_budget_event(event, app.state.database_engine, app.state.connections)
