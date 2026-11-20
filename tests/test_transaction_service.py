from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_hex
from unittest.mock import Mock
from uuid import uuid4

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def mock_user_service():
    def respond(request):
        user_id = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"id": user_id})

    return Mock(side_effect=respond)


@pytest.fixture
def client(tmp_path, monkeypatch, mock_user_service):
    monkeypatch.setenv("RABBITMQ_URL", "")
    service_path = Path(__file__).resolve().parents[1] / "services" / "transaction-service"
    monkeypatch.syspath_prepend(str(service_path))
    monkeypatch.setenv("TRANSACTION_DB_PATH", str(tmp_path / "transactions.db"))
    monkeypatch.setenv("JWT_SECRET", token_hex(32))
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", token_hex(32))
    monkeypatch.setenv("USER_SERVICE_URL", "http://user-service.test")

    from transaction_service.main import app

    with TestClient(app) as test_client:
        with httpx.Client(
            base_url="http://user-service.test",
            transport=httpx.MockTransport(mock_user_service),
        ) as user_service_client:
            app.state.user_service_client = user_service_client
            yield test_client


def user_headers(client, user_id, *, expires_in=3600):
    token = jwt.encode(
        {"sub": user_id, "exp": datetime.now(UTC) + timedelta(seconds=expires_in)},
        client.app.state.jwt_secret,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def owner(client):
    user_id = str(uuid4())
    return user_id, user_headers(client, user_id)


@pytest.fixture
def category(client, owner):
    _, headers = owner
    response = client.post("/categories", json={"name": "Groceries"}, headers=headers)
    assert response.status_code == 201
    return response.json()


@pytest.fixture
def expense(category):
    return {
        "category_id": category["id"],
        "type": "expense",
        "amount_cents": 1234,
        "occurred_at": "2026-11-17T09:00:00+01:00",
        "note": "Weekly shop",
    }


@pytest.fixture
def internal_headers(client):
    return {"X-Internal-Service-Secret": client.app.state.internal_service_secret}


def test_create_and_list_categories(client, owner):
    user_id, headers = owner
    response = client.post(
        "/categories", json={"name": " Groceries ", "user_id": str(uuid4())}, headers=headers
    )

    assert response.status_code == 201
    category = response.json()
    assert category == {"id": category["id"], "name": "Groceries", "user_id": user_id}
    assert client.get("/categories", headers=headers).json() == [category]


def test_duplicate_category_names_are_scoped_to_user(client, owner, category):
    _, headers = owner
    name = {"name": " groceries "}
    assert client.post("/categories", json=name, headers=headers).status_code == 409

    another_user = user_headers(client, str(uuid4()))
    assert client.post("/categories", json=name, headers=another_user).status_code == 201
    assert client.get("/categories", headers=headers).json() == [category]


def test_reject_blank_category_name(client, owner):
    _, headers = owner

    response = client.post("/categories", json={"name": "   "}, headers=headers)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "name"]


def test_transaction_lifecycle(client, owner, expense):
    user_id, headers = owner
    response = client.post(
        "/transactions", json={**expense, "user_id": str(uuid4())}, headers=headers
    )

    assert response.status_code == 201
    transaction = response.json()
    assert transaction["user_id"] == user_id
    assert transaction["amount_cents"] == 1234
    assert transaction["occurred_at"] == "2026-11-17T08:00:00Z"
    assert transaction["note"] == "Weekly shop"
    assert client.get("/transactions", headers=headers).json() == [transaction]

    new_category = client.post("/categories", json={"name": "Salary"}, headers=headers).json()
    url = f"/transactions/{transaction['id']}"
    response = client.put(
        url,
        json={
            "category_id": new_category["id"],
            "type": "income",
            "amount_cents": 85000,
            "occurred_at": "2026-11-18T07:00:00Z",
        },
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json() == {
        "id": transaction["id"],
        "user_id": user_id,
        "category_id": new_category["id"],
        "type": "income",
        "amount_cents": 85000,
        "occurred_at": "2026-11-18T07:00:00Z",
        "note": None,
    }
    response = client.delete(url, headers=headers)

    assert response.status_code == 204
    assert response.content == b""
    assert client.get("/transactions", headers=headers).json() == []
    assert client.delete(url, headers=headers).status_code == 404


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("amount_cents", 0),
        ("amount_cents", -1),
        ("amount_cents", 12.5),
        ("amount_cents", "1200"),
        ("amount_cents", True),
        ("amount_cents", 2**63),
        ("type", "refund"),
        ("occurred_at", "2026-11-17T08:00:00"),
        ("category_id", "invalid-uuid"),
    ],
)
def test_transaction_validation(client, owner, expense, mock_user_service, field, value):
    _, headers = owner

    response = client.post("/transactions", json={**expense, field: value}, headers=headers)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
    mock_user_service.assert_not_called()


def test_create_and_update_reject_missing_or_foreign_category(client, owner, expense):
    _, headers = owner
    other_headers = user_headers(client, str(uuid4()))
    other_category = client.post("/categories", json={"name": "Travel"}, headers=other_headers).json()
    transaction = client.post("/transactions", json=expense, headers=headers).json()
    url = f"/transactions/{transaction['id']}"

    for category_id in (str(uuid4()), other_category["id"]):
        payload = {**expense, "category_id": category_id}
        create = client.post("/transactions", json=payload, headers=headers)
        update = client.put(url, json=payload, headers=headers)
        assert create.status_code == update.status_code == 404
        assert create.json() == update.json() == {"detail": "Category not found."}

    assert client.get("/transactions", headers=headers).json() == [transaction]


def test_authenticated_users_cannot_see_or_edit_each_others_data(client, owner, expense):
    _, headers = owner
    transaction = client.post("/transactions", json=expense, headers=headers).json()
    other_headers = user_headers(client, str(uuid4()))
    url = f"/transactions/{transaction['id']}"

    assert client.get("/categories", headers=other_headers).json() == []
    assert client.get("/transactions", headers=other_headers).json() == []
    assert client.put(url, json=expense, headers=other_headers).status_code == 404
    assert client.delete(url, headers=other_headers).status_code == 404
    assert client.get("/transactions", headers=headers).json() == [transaction]


@pytest.mark.parametrize("authorization", [None, "Bearer broken-token", "Basic credentials"])
def test_lists_require_valid_bearer_authentication(client, authorization):
    headers = {"Authorization": authorization} if authorization else {}
    for url in ("/categories", "/transactions"):
        response = client.get(url, headers=headers)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"


def test_expired_token_is_rejected(client):
    headers = user_headers(client, str(uuid4()), expires_in=-60)

    assert client.get("/transactions", headers=headers).status_code == 401


def test_monthly_expense_total_uses_utc_bounds_and_filters(client, owner, expense, internal_headers):
    user_id, headers = owner
    other_headers = user_headers(client, str(uuid4()))
    other_category = client.post("/categories", json={"name": "Travel"}, headers=headers).json()
    foreign_category = client.post(
        "/categories", json={"name": "Groceries"}, headers=other_headers
    ).json()
    entries = [
        ("expense", "2024-01-31T23:59:59.999999Z", 1000),
        ("expense", "2024-02-01T01:00:00+01:00", 1200),
        ("expense", "2024-03-01T00:59:59.999999+01:00", 250),
        ("expense", "2024-03-01T00:00:00Z", 1000),
        ("income", "2024-02-05T12:00:00Z", 700),
    ]
    for kind, occurred_at, cents in entries:
        payload = {**expense, "type": kind, "occurred_at": occurred_at, "amount_cents": cents}
        assert client.post("/transactions", json=payload, headers=headers).status_code == 201
    for category_id, owner_headers in (
        (other_category["id"], headers),
        (foreign_category["id"], other_headers),
    ):
        payload = {**expense, "occurred_at": "2024-02-05T12:00:00Z", "category_id": category_id}
        assert client.post("/transactions", json=payload, headers=owner_headers).status_code == 201

    params = {"user_id": user_id, "category_id": expense["category_id"], "month": "2024-02"}
    url = "/internal/expenses/total"
    response = client.get(url, params=params, headers=internal_headers)

    assert response.status_code == 200
    assert response.json() == {"total_cents": 1450}
    empty = client.get(url, params={**params, "month": "2024-04"}, headers=internal_headers)
    assert empty.json() == {"total_cents": 0}
    foreign = client.get(
        url, params={**params, "category_id": foreign_category["id"]}, headers=internal_headers
    )
    assert foreign.status_code == 404


def test_monthly_expense_total_supports_large_integer_sums(client, owner, expense, internal_headers):
    user_id, headers = owner
    cents = 2**63 - 1
    for _ in range(2):
        response = client.post("/transactions", json={**expense, "amount_cents": cents}, headers=headers)
        assert response.status_code == 201

    response = client.get(
        "/internal/expenses/total",
        params={"user_id": user_id, "category_id": expense["category_id"], "month": "2026-11"},
        headers=internal_headers,
    )

    assert response.status_code == 200
    assert response.json() == {"total_cents": 2 * cents}


@pytest.mark.parametrize("month", ["2024-2", "2024-13", "0000-01"])
def test_monthly_expense_total_rejects_invalid_month(client, owner, category, internal_headers, month):
    user_id, _ = owner
    response = client.get(
        "/internal/expenses/total",
        params={"user_id": user_id, "category_id": category["id"], "month": month},
        headers=internal_headers,
    )

    assert response.status_code == 422


def test_internal_total_requires_shared_secret(client, owner, category):
    user_id, headers = owner
    params = {"user_id": user_id, "category_id": category["id"], "month": "2026-11"}
    url = "/internal/expenses/total"

    assert client.get(url, params=params, headers=headers).status_code == 401
    wrong_secret = {"X-Internal-Service-Secret": token_hex(32)}
    assert client.get(url, params=params, headers=wrong_secret).status_code == 401


def test_create_transaction_validates_user_over_http(client, owner, expense, mock_user_service):
    user_id, headers = owner
    response = client.post("/transactions", json=expense, headers=headers)

    assert response.status_code == 201
    mock_user_service.assert_called_once()
    (request,) = mock_user_service.call_args.args
    assert request.method == "GET"
    assert str(request.url) == f"http://user-service.test/internal/users/{user_id}"
    assert request.headers["X-Internal-Service-Secret"] == client.app.state.internal_service_secret
    assert "Authorization" not in request.headers


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout])
def test_user_service_unavailability_does_not_save_transaction(
    client, owner, expense, mock_user_service, error
):
    _, headers = owner
    mock_user_service.side_effect = error("Unavailable in test")

    response = client.post("/transactions", json=expense, headers=headers)

    assert response.status_code == 503
    assert response.json() == {"detail": "User Service is unavailable for user validation."}
    assert client.get("/transactions", headers=headers).json() == []


@pytest.mark.parametrize(("upstream_status", "expected"), [(404, 401), (500, 503), (401, 503)])
def test_failed_user_service_response_rejects_create(
    client, owner, expense, mock_user_service, upstream_status, expected
):
    _, headers = owner
    mock_user_service.side_effect = None
    mock_user_service.return_value = httpx.Response(upstream_status)

    response = client.post("/transactions", json=expense, headers=headers)

    assert response.status_code == expected
    assert client.get("/transactions", headers=headers).json() == []


def test_health(client, mock_user_service):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    mock_user_service.assert_not_called()


def test_publishes_documented_transaction_events_after_commit(client, owner, expense):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import UUID

    _, headers = owner
    exchange = SimpleNamespace(publish=AsyncMock())
    client.app.state.event_exchange = exchange
    created = client.post("/transactions", json=expense, headers=headers)
    assert created.status_code == 201
    transaction_id = created.json()["id"]
    url = f"/transactions/{transaction_id}"
    updated = client.put(url, json={**expense, "amount_cents": 2000, "type": "income"}, headers=headers)
    assert updated.status_code == 200
    assert client.delete(url, headers=headers).status_code == 204

    calls = exchange.publish.await_args_list
    messages = [call.args[0] for call in calls]
    payloads = [json.loads(message.body) for message in messages]
    assert [message.type for message in messages] == [
        "TransactionCreated", "TransactionUpdated", "TransactionDeleted"
    ]
    assert [call.kwargs["routing_key"] for call in calls] == [
        "transaction.created", "transaction.updated", "transaction.deleted"
    ]
    assert len({UUID(payload["event_id"]) for payload in payloads}) == 3
    assert all(payload["transaction_id"] == transaction_id for payload in payloads)
    assert payloads[0]["amount_cents"] == payloads[1]["old_amount_cents"] == 1234
    assert payloads[1]["new_amount_cents"] == payloads[2]["amount_cents"] == 2000
    assert payloads[1]["old_type"] == "expense" and payloads[1]["new_type"] == "income"
    assert payloads[0]["occurred_at"].endswith("+00:00")


def test_publish_failure_reports_committed_transaction(client, owner, expense):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    _, headers = owner
    client.app.state.event_exchange = SimpleNamespace(
        publish=AsyncMock(side_effect=ConnectionError("Broker unavailable"))
    )

    response = client.post("/transactions", json=expense, headers=headers)

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["committed"] is True
    records = client.get("/transactions", headers=headers).json()
    assert len(records) == 1 and records[0]["id"] == detail["transaction_id"]
