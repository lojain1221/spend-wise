import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing
from pathlib import Path
from secrets import token_hex
from time import monotonic, sleep
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

import aio_pika
import httpx
import pytest
from websockets.sync.client import connect


pytestmark = pytest.mark.skipif(
    os.getenv("SPENDWISE_RABBITMQ_INTEGRATION") != "1",
    reason="Set SPENDWISE_RABBITMQ_INTEGRATION=1 to run the local Docker integration test.",
)


def stop_service(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def wait_until(check, description):
    deadline = monotonic() + 15
    while monotonic() < deadline:
        result = check()
        if result:
            return result
        sleep(0.05)
    raise AssertionError(f"Timed out waiting for {description}.")


@pytest.fixture
def live_services(tmp_path):
    root = Path(__file__).resolve().parents[1]
    settings = dict(
        line.split("=", 1) for line in (root / ".env.rabbitmq").read_text().splitlines() if "=" in line
    )
    broker_url = os.getenv("RABBITMQ_URL") or (
        f"amqp://{quote(settings['RABBITMQ_DEFAULT_USER'], safe='')}:"
        f"{quote(settings['RABBITMQ_DEFAULT_PASS'], safe='')}@127.0.0.1/"
    )
    identifier = uuid4().hex
    environment = {
        **os.environ,
        "JWT_SECRET": token_hex(32),
        "INTERNAL_SERVICE_SECRET": token_hex(32),
        "USER_DB_PATH": str(tmp_path / "users.db"),
        "TRANSACTION_DB_PATH": str(tmp_path / "transactions.db"),
        "BUDGET_DB_PATH": str(tmp_path / "budgets.db"),
        "NOTIFICATION_DB_PATH": str(tmp_path / "notifications.db"),
        "USER_SERVICE_URL": "http://127.0.0.1:8001",
        "TRANSACTION_SERVICE_URL": "http://127.0.0.1:8002",
        "RABBITMQ_URL": broker_url,
        "RABBITMQ_EXCHANGE": f"spendwise.test.{identifier}",
        "RABBITMQ_BUDGET_QUEUE": f"spendwise.test.budget.{identifier}",
        "RABBITMQ_NOTIFICATION_QUEUE": f"spendwise.test.notification.{identifier}",
    }

    async def cleanup_broker():
        connection = await aio_pika.connect_robust(broker_url)
        async with connection:
            channel = await connection.channel()
            for name in ("RABBITMQ_BUDGET_QUEUE", "RABBITMQ_NOTIFICATION_QUEUE"):
                queue = await channel.get_queue(environment[name])
                await queue.delete(if_unused=False, if_empty=False)
            exchange = await channel.get_exchange(environment["RABBITMQ_EXCHANGE"])
            await exchange.delete(if_unused=False)

    with ExitStack() as stack:
        http = stack.enter_context(httpx.Client(trust_env=False, timeout=6))
        processes = {}

        def start(name, port, module, *, messaging=True):
            log_path = tmp_path / f"{name}-{uuid4().hex}.log"
            log = stack.enter_context(log_path.open("wb"))
            process_environment = {**environment}
            if not messaging:
                process_environment["RABBITMQ_URL"] = ""
            process = subprocess.Popen(
                [sys.executable, "-B", "-m", "uvicorn", "--app-dir", f"services/{name}-service",
                 module, "--host", "127.0.0.1", "--port", str(port)],
                cwd=root, env=process_environment, stdout=log, stderr=subprocess.STDOUT,
            )
            stack.callback(stop_service, process)
            processes[name] = process

            def ready():
                if process.poll() is not None:
                    raise AssertionError(log_path.read_text())
                if f"Uvicorn running on http://127.0.0.1:{port}" not in log_path.read_text():
                    return False
                return http.get(f"http://127.0.0.1:{port}/health").status_code == 200

            wait_until(ready, f"{name} startup")

        start("user", 8001, "main:app")
        start("transaction", 8002, "transaction_service.main:app")
        start("budget", 8003, "budget_service.main:app")
        start("notification", 8004, "notification_service.main:app")
        try:
            yield http, environment, processes, start, tmp_path
        finally:
            for process in processes.values():
                stop_service(process)
            asyncio.run(cleanup_broker())


def test_four_service_rabbitmq_flow(live_services):
    http, environment, processes, start, directory = live_services
    user_url = "http://127.0.0.1:8001"
    transaction_url = "http://127.0.0.1:8002"
    budget_url = "http://127.0.0.1:8003"
    notification_url = "http://127.0.0.1:8004"
    password = token_hex(16)
    registered = http.post(
        f"{user_url}/auth/register",
        json={"email": "rabbitmq@example.com", "password": password, "display_name": "RabbitMQ Demo"},
    )
    assert registered.status_code == 201
    user_id = registered.json()["id"]
    login = http.post(f"{user_url}/auth/login", json={"email": "rabbitmq@example.com", "password": password})
    assert login.status_code == 200
    token = login.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    def create_category(name):
        response = http.post(f"{transaction_url}/categories", json={"name": name}, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()["id"]

    def create_budget(category_id, month="2026-11"):
        response = http.post(
            f"{budget_url}/budgets",
            json={"category_id": category_id, "month": month, "limit_cents": 1000},
            headers=headers,
        )
        assert response.status_code == 201, response.text
        return response.json()

    def create_transaction(category_id, amount, kind="expense", date="2026-11-17T00:00:00Z"):
        response = http.post(
            f"{transaction_url}/transactions",
            json={"category_id": category_id, "type": kind, "amount_cents": amount, "occurred_at": date},
            headers=headers,
        )
        assert response.status_code == 201, response.text
        return response.json()

    def wait_spending(budget_id, cents):
        return wait_until(
            lambda: any(
                row["id"] == budget_id and row["spent_cents"] == cents
                for row in http.get(f"{budget_url}/budgets", headers=headers).json()
            ),
            f"budget total {cents}",
        )

    def notifications():
        response = http.get(f"{notification_url}/notifications", headers=headers)
        assert response.status_code == 200
        return response.json()

    def wait_queues_empty():
        parsed = urlsplit(environment["RABBITMQ_URL"])
        auth = (unquote(parsed.username), unquote(parsed.password))
        management = os.getenv("RABBITMQ_MANAGEMENT_URL", "http://127.0.0.1:15672")

        def empty():
            for key in ("RABBITMQ_BUDGET_QUEUE", "RABBITMQ_NOTIFICATION_QUEUE"):
                response = http.get(
                    f"{management}/api/queues/%2F/{quote(environment[key], safe='')}", auth=auth
                )
                assert response.status_code == 200
                data = response.json()
                if data.get("messages", 1) or data.get("messages_unacknowledged", 1):
                    return False
            return True

        wait_until(empty, "RabbitMQ acknowledgments")

    async def publish(event_name, routing_key, payload):
        connection = await aio_pika.connect_robust(environment["RABBITMQ_URL"])
        async with connection:
            channel = await connection.channel(publisher_confirms=True)
            exchange = await channel.get_exchange(environment["RABBITMQ_EXCHANGE"])
            await exchange.publish(
                aio_pika.Message(
                    body=json.dumps(payload).encode(), type=event_name,
                    message_id=payload.get("event_id"), delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                ),
                routing_key=routing_key,
            )

    category_id = create_category("Groceries")
    budget = create_budget(category_id)
    with connect("ws://127.0.0.1:8004/ws/notifications") as websocket:
        websocket.send(json.dumps({"token": token}))
        assert json.loads(websocket.recv(timeout=5)) == {"type": "authenticated"}
        first = create_transaction(category_id, 800)
        wait_spending(budget["id"], 800)
        warning = json.loads(websocket.recv(timeout=5))["notification"]
        assert warning["kind"] == "budget_warning"
        second = create_transaction(category_id, 200)
        wait_spending(budget["id"], 1000)
        assert json.loads(websocket.recv(timeout=5))["notification"]["kind"] == "budget_limit_reached"
        wait_queues_empty()

        with closing(sqlite3.connect(directory / "budgets.db")) as db:
            transaction_event_id = db.execute(
                "SELECT event_id FROM processed_events ORDER BY processed_at LIMIT 1"
            ).fetchone()[0]
        asyncio.run(publish("TransactionCreated", "transaction.created", {
            "event_id": transaction_event_id, "transaction_id": first["id"], "user_id": user_id,
            "category_id": category_id, "type": "expense", "amount_cents": 800,
            "occurred_at": first["occurred_at"],
        }))
        asyncio.run(publish("BudgetThresholdReached", "budget.threshold_reached", {
            "event_id": warning["event_id"], "budget_id": budget["id"], "user_id": user_id,
            "month": "2026-11", "threshold": 80, "spent_cents": 800, "limit_cents": 1000,
        }))
        wait_queues_empty()
        assert len(notifications()) == 2
        wait_spending(budget["id"], 1000)

        changed = {key: first[key] for key in ("category_id", "type", "amount_cents", "occurred_at", "note")}
        changed["amount_cents"] = 500
        assert http.put(f"{transaction_url}/transactions/{first['id']}", json=changed, headers=headers).status_code == 200
        wait_spending(budget["id"], 700)
        assert http.delete(f"{transaction_url}/transactions/{second['id']}", headers=headers).status_code == 204
        wait_spending(budget["id"], 500)
        create_transaction(category_id, 9000, kind="income")
        wait_queues_empty()
        wait_spending(budget["id"], 500)

        third = create_transaction(category_id, 400)
        wait_spending(budget["id"], 900)
        assert json.loads(websocket.recv(timeout=5))["notification"]["kind"] == "budget_warning"
        move_category = create_category("Travel")
        destination = create_budget(move_category, month="2026-12")
        moved = {
            "category_id": move_category, "type": "expense", "amount_cents": 400,
            "occurred_at": "2026-11-30T23:30:00-01:00",
        }
        assert http.put(f"{transaction_url}/transactions/{third['id']}", json=moved, headers=headers).status_code == 200
        wait_spending(budget["id"], 500)
        wait_spending(destination["id"], 400)
        moved["type"] = "income"
        assert http.put(f"{transaction_url}/transactions/{third['id']}", json=moved, headers=headers).status_code == 200
        wait_spending(destination["id"], 0)
        wait_queues_empty()

    count_before = len(notifications())
    with closing(sqlite3.connect(directory / "budgets.db")) as db:
        processed_before = db.execute("SELECT COUNT(*) FROM processed_events").fetchone()[0]
    stop_service(processes["budget"])
    start("budget", 8003, "budget_service.main:app", messaging=False)
    existing_category = create_category("Already spent")
    create_transaction(existing_category, 900)
    initialized = create_budget(existing_category)
    assert initialized["spent_cents"] == 900
    stop_service(processes["budget"])
    start("budget", 8003, "budget_service.main:app")
    def queued_event_processed():
        with closing(sqlite3.connect(directory / "budgets.db")) as db:
            return db.execute("SELECT COUNT(*) FROM processed_events").fetchone()[0] > processed_before
    wait_until(queued_event_processed, "queued initialization event processing")
    wait_queues_empty()
    wait_spending(initialized["id"], 900)
    assert len(notifications()) == count_before

    asyncio.run(publish("TransactionCreated", "transaction.created", {"broken": "payload"}))
    wait_until(
        lambda: any("Rejecting malformed event" in path.read_text() for path in directory.glob("budget-*.log")),
        "logged malformed-message rejection",
    )
    wait_queues_empty()
    assert http.get(f"{budget_url}/health").status_code == 200
