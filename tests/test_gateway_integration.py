import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_hex

import jwt
import pytest
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.sync.client import connect

from test_rabbitmq_integration import live_services, stop_service, wait_until


pytestmark = pytest.mark.skipif(
    os.getenv("SPENDWISE_GATEWAY_INTEGRATION") != "1",
    reason="Set SPENDWISE_GATEWAY_INTEGRATION=1 to run the live Gateway check.",
)


def test_gateway_routes_rest_and_websocket_through_all_services(live_services):
    http, environment, processes, _start, directory = live_services
    root = Path(__file__).resolve().parents[1]
    gateway_url = "http://127.0.0.1:8000"
    websocket_url = "ws://127.0.0.1:8000/ws/notifications"
    gateway_environment = {
        **environment,
        "BUDGET_SERVICE_URL": "http://127.0.0.1:8003",
        "NOTIFICATION_SERVICE_URL": "http://127.0.0.1:8004",
    }
    log_path = directory / "gateway.log"
    with log_path.open("wb") as log:
        gateway = subprocess.Popen(
            [sys.executable, "-B", "-m", "uvicorn", "gateway.main:app",
             "--host", "127.0.0.1", "--port", "8000"],
            cwd=root, env=gateway_environment, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            def ready():
                if gateway.poll() is not None:
                    raise AssertionError(log_path.read_text())
                if "Uvicorn running on http://127.0.0.1:8000" not in log_path.read_text():
                    return False
                return http.get(f"{gateway_url}/health").status_code == 200

            wait_until(ready, "Gateway startup")
            credentials = {"email": "gateway@example.com", "password": token_hex(16)}
            registration = http.post(
                f"{gateway_url}/auth/register", json={**credentials, "display_name": "Gateway Demo"}
            )
            assert registration.status_code == 201, registration.text
            user_id = registration.json()["id"]
            login = http.post(f"{gateway_url}/auth/login", json=credentials)
            assert login.status_code == 200
            token = login.json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}
            assert http.get(f"{gateway_url}/users/me", headers=headers).json() == registration.json()
            category = http.post(f"{gateway_url}/categories", json={"name": "Groceries"}, headers=headers)
            assert category.status_code == 201, category.text
            category_id = category.json()["id"]
            assert http.get(f"{gateway_url}/categories", headers=headers).json() == [category.json()]
            budget = http.post(
                f"{gateway_url}/budgets",
                json={"category_id": category_id, "month": "2026-11", "limit_cents": 1000},
                headers=headers,
            )
            assert budget.status_code == 201, budget.text
            assert budget.json()["spent_cents"] == 0

            def budget_spending():
                response = http.get(
                    f"{gateway_url}/budgets", params={"month": "2026-11"}, headers=headers
                )
                assert response.status_code == 200
                return response.json()[0]["spent_cents"]

            with connect(websocket_url) as websocket:
                websocket.send(json.dumps({"token": token}))
                assert json.loads(websocket.recv(timeout=5)) == {"type": "authenticated"}
                payload = {
                    "category_id": category_id, "type": "expense", "amount_cents": 800,
                    "occurred_at": "2026-11-17T12:00:00Z",
                }
                first = http.post(f"{gateway_url}/transactions", json=payload, headers=headers)
                assert first.status_code == 201, first.text
                wait_until(lambda: budget_spending() == 800, "80 percent spending through Gateway")
                warning = json.loads(websocket.recv(timeout=5))["notification"]
                assert warning["kind"] == "budget_warning"
                second = http.post(
                    f"{gateway_url}/transactions", json={**payload, "amount_cents": 200}, headers=headers
                )
                assert second.status_code == 201
                wait_until(lambda: budget_spending() == 1000, "100 percent spending through Gateway")
                assert json.loads(websocket.recv(timeout=5))["notification"]["kind"] == "budget_limit_reached"
                history = http.get(f"{gateway_url}/notifications", headers=headers)
                assert history.status_code == 200 and len(history.json()) == 2

            read_url = f"{gateway_url}/notifications/{warning['id']}/read"
            marked = http.patch(read_url, headers=headers)
            assert marked.status_code == 200 and marked.json()["read_at"] is not None
            assert http.patch(read_url, headers=headers).json() == marked.json()
            changed = http.put(
                f"{gateway_url}/transactions/{first.json()['id']}",
                json={**payload, "amount_cents": 500}, headers=headers,
            )
            assert changed.status_code == 200
            wait_until(lambda: budget_spending() == 700, "edited expense through Gateway")
            deleted = http.delete(
                f"{gateway_url}/transactions/{second.json()['id']}", headers=headers
            )
            assert deleted.status_code == 204 and deleted.content == b""
            wait_until(lambda: budget_spending() == 500, "deleted expense through Gateway")
            assert len(http.get(f"{gateway_url}/transactions", headers=headers).json()) == 1
            assert http.get(f"{gateway_url}/budgets?month=2026-10", headers=headers).json() == []
            assert http.get(f"{gateway_url}/users/me").status_code == 401
            assert http.get(f"{gateway_url}/internal/users/{user_id}", headers=headers).status_code == 404
            assert http.get(f"{gateway_url}/internal/expenses/total", headers=headers).status_code == 404

            expired = jwt.encode(
                {"sub": user_id, "exp": datetime.now(UTC) - timedelta(minutes=1)},
                environment["JWT_SECRET"], algorithm="HS256",
            )
            for invalid in ("invalid-token", expired):
                with connect(websocket_url) as websocket:
                    websocket.send(json.dumps({"token": invalid}))
                    with pytest.raises(ConnectionClosedError) as closed:
                        websocket.recv(timeout=5)
                    assert closed.value.rcvd.code == 1008

            stop_service(processes["notification"])
            assert http.get(f"{gateway_url}/notifications", headers=headers).status_code == 503
            with pytest.raises(InvalidStatus) as denied:
                with connect(websocket_url):
                    pass
            assert denied.value.response.status_code == 503
        finally:
            stop_service(gateway)
