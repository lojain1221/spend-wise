import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
from websockets.sync.client import connect

from test_rabbitmq_integration import wait_until


pytestmark = pytest.mark.skipif(
    os.getenv("SPENDWISE_COMPOSE_INTEGRATION") != "1",
    reason="Set SPENDWISE_COMPOSE_INTEGRATION=1 to check the running SpendWise Compose stack.",
)


def compose(*arguments):
    root = Path(__file__).resolve().parents[1]
    return subprocess.run(
        ["docker", "compose", "--project-name", "spendwise", *arguments],
        cwd=root, check=True, capture_output=True, text=True, timeout=180,
    ).stdout


def test_compose_system_and_persistent_data():
    # Opt-in: recreates this project's containers, retaining all named volumes.
    root = Path(__file__).resolve().parents[1]
    settings = dict(
        line.split("=", 1) for line in (root / ".env").read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
    )
    credentials = {"email": f"compose-{uuid4().hex}@example.com", "password": token_hex(16)}
    occurred_at = datetime.now(UTC).isoformat()
    month = occurred_at[:7]

    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False, timeout=8) as http:
        for path, marker in [("/", "SpendWise"), ("/style.css", ".workspace"), ("/app.js", "parseAmountToCents")]:
            asset = http.get(path)
            assert asset.status_code == 200 and marker in asset.text

        registered = http.post("/auth/register", json={**credentials, "display_name": "Compose Demo"})
        assert registered.status_code == 201
        login = http.post("/auth/login", json=credentials)
        assert login.status_code == 200
        token = login.json()["access_token"]
        http.headers["Authorization"] = f"Bearer {token}"
        category = http.post("/categories", json={"name": "Compose groceries"})
        assert category.status_code == 201
        category_id = category.json()["id"]
        budget = http.post("/budgets", json={"category_id": category_id, "month": month, "limit_cents": 1000})
        assert budget.status_code == 201 and budget.json()["spent_cents"] == 0
        payload = {"category_id": category_id, "type": "expense", "amount_cents": 800, "occurred_at": occurred_at}

        def spending():
            response = http.get("/budgets", params={"month": month})
            assert response.status_code == 200
            return response.json()[0]["spent_cents"]

        with connect("ws://127.0.0.1:8000/ws/notifications") as websocket:
            websocket.send(json.dumps({"token": token}))
            assert json.loads(websocket.recv(timeout=8)) == {"type": "authenticated"}
            first = http.post("/transactions", json=payload)
            assert first.status_code == 201
            wait_until(lambda: spending() == 800, "Compose 80% spending")
            warning = json.loads(websocket.recv(timeout=8))["notification"]
            assert warning["kind"] == "budget_warning"
            second = http.post("/transactions", json={**payload, "amount_cents": 200})
            assert second.status_code == 201
            wait_until(lambda: spending() == 1000, "Compose 100% spending")
            limit_alert = json.loads(websocket.recv(timeout=8))["notification"]
            assert limit_alert["kind"] == "budget_limit_reached"

        marked = http.patch(f"/notifications/{warning['id']}/read")
        assert marked.status_code == 200 and marked.json()["read_at"] is not None
        changed = http.put(f"/transactions/{first.json()['id']}", json={**payload, "amount_cents": 500})
        assert changed.status_code == 200
        wait_until(lambda: spending() == 700, "Compose transaction update")
        assert http.delete(f"/transactions/{second.json()['id']}").status_code == 204
        wait_until(lambda: spending() == 500, "Compose transaction deletion")
        income = http.post("/transactions", json={**payload, "type": "income", "amount_cents": 2000})
        assert income.status_code == 201
        assert http.get("/internal/expenses/total").status_code == 404

        history = http.get("/notifications").json()
        assert len(history) == 2
        assert any(row["id"] == warning["id"] and row["read_at"] for row in history)
        assert any(row["id"] == limit_alert["id"] for row in history)
        old_containers = compose("ps", "--quiet").splitlines()
        assert len(old_containers) == 6

        # Leave one real event waiting, then prove RabbitMQ retains it too.
        compose("stop", "budget-service")
        pending = http.post("/transactions", json={**payload, "amount_cents": 1})
        assert pending.status_code == 201
        management_auth = (settings["RABBITMQ_DEFAULT_USER"], settings["RABBITMQ_DEFAULT_PASS"])
        queue_url = "http://127.0.0.1:15672/api/queues/%2F/" + quote("spendwise.budget", safe="")

        def event_is_queued():
            response = http.get(queue_url, auth=management_auth)
            assert response.status_code == 200
            return response.json().get("messages_ready", 0) >= 1

        wait_until(event_is_queued, "queued event before Compose shutdown")
        transactions = http.get("/transactions").json()
        assert len(transactions) == 3
        categories = http.get("/categories").json()

        compose("down")  # No --volumes: preserve all five data volumes.
        compose("up", "-d", "--wait", "--wait-timeout", "120")
        new_containers = compose("ps", "--quiet").splitlines()
        assert len(new_containers) == 6
        assert set(old_containers).isdisjoint(new_containers)

        assert http.post("/auth/login", json=credentials).status_code == 200
        assert http.get("/users/me").json() == registered.json()
        assert http.get("/categories").json() == categories
        assert http.get("/transactions").json() == transactions
        wait_until(lambda: spending() == 501, "persisted queued event processed after restart")
        restored_budget = http.get("/budgets").json()[0]
        assert restored_budget["id"] == budget.json()["id"]
        assert restored_budget["limit_cents"] == 1000
        assert http.get("/notifications").json() == history
