import asyncio
from contextlib import asynccontextmanager
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def event_modules(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    for service in ("transaction", "budget", "notification"):
        monkeypatch.syspath_prepend(str(root / "services" / f"{service}-service"))
    return {name: import_module(f"{name}_service.events") for name in ("transaction", "budget", "notification")}


@pytest.mark.parametrize("service", ["budget", "notification"])
@pytest.mark.parametrize(
    ("failure", "method", "requeue"),
    [(None, "ack", None), (ValueError("bad message"), "reject", False), (ConnectionError("down"), "nack", True)],
)
def test_message_acknowledgments(event_modules, monkeypatch, service, failure, method, requeue):
    module = event_modules[service]
    message = SimpleNamespace(message_id="test-event", ack=AsyncMock(), reject=AsyncMock(), nack=AsyncMock())

    async def messages():
        yield message
        raise asyncio.CancelledError

    @asynccontextmanager
    async def iterator():
        yield messages()

    async def no_wait(_delay):
        pass

    monkeypatch.setattr(module.asyncio, "sleep", no_wait)
    handler = AsyncMock(side_effect=failure)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(module.consume(SimpleNamespace(iterator=iterator), handler))

    expected = getattr(message, method)
    if requeue is None:
        expected.assert_awaited_once_with()
    else:
        expected.assert_awaited_once_with(requeue=requeue)
    for other in {"ack", "reject", "nack"} - {method}:
        getattr(message, other).assert_not_awaited()


@pytest.mark.parametrize("service", ["transaction", "budget", "notification"])
def test_broker_topology_and_clean_shutdown(event_modules, monkeypatch, service):
    module = event_modules[service]
    monkeypatch.setenv("RABBITMQ_URL", "amqp://broker.test/")
    budget_queue = SimpleNamespace(bind=AsyncMock())
    notification_queue = SimpleNamespace(bind=AsyncMock())
    exchange = object()
    channel = SimpleNamespace(
        set_qos=AsyncMock(),
        declare_exchange=AsyncMock(return_value=exchange),
        declare_queue=AsyncMock(side_effect=[budget_queue, notification_queue]),
    )
    connection = SimpleNamespace(channel=AsyncMock(return_value=channel), close=AsyncMock())
    connect = AsyncMock(return_value=connection)
    monkeypatch.setattr(module.aio_pika, "connect_robust", connect)
    app = SimpleNamespace(state=SimpleNamespace())

    async def run_lifespan():
        with pytest.raises(RuntimeError, match="shutdown"):
            async with module.rabbitmq(app):
                assert app.state.event_exchange is exchange
                raise RuntimeError("shutdown")

    asyncio.run(run_lifespan())

    connection.channel.assert_awaited_once_with(publisher_confirms=True, on_return_raises=True)
    assert channel.declare_queue.await_count == 2
    assert all(call.kwargs["durable"] for call in channel.declare_queue.await_args_list)
    budget_queue.bind.assert_awaited_once_with(exchange, "transaction.*")
    notification_queue.bind.assert_awaited_once_with(exchange, "budget.threshold_reached")
    connection.close.assert_awaited_once()
    assert app.state.event_exchange is None


@pytest.mark.parametrize("service", ["budget", "notification"])
def test_lost_acknowledgment_resumes_consumption(event_modules, monkeypatch, service):
    module = event_modules[service]
    message = SimpleNamespace(
        message_id="redelivered-event",
        ack=AsyncMock(side_effect=[module.aio_pika.exceptions.ChannelInvalidStateError(), None]),
        reject=AsyncMock(), nack=AsyncMock(),
    )
    attempts = 0

    async def messages():
        nonlocal attempts
        attempts += 1
        yield message
        raise asyncio.CancelledError

    @asynccontextmanager
    async def iterator():
        yield messages()

    async def no_wait(_delay):
        pass

    monkeypatch.setattr(module.asyncio, "sleep", no_wait)
    handler = AsyncMock()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(module.consume(SimpleNamespace(iterator=iterator), handler))

    assert attempts == 2
    assert handler.await_count == message.ack.await_count == 2
    message.reject.assert_not_awaited()
