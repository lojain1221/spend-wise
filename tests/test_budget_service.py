from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_hex
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session


@pytest.fixture
def transaction_service():
    return Mock(return_value=httpx.Response(200, json={"total_cents": 0}))


@pytest.fixture
def client(tmp_path, monkeypatch, transaction_service):
    monkeypatch.setenv("RABBITMQ_URL", "")
    service_path = Path(__file__).resolve().parents[1] / "services" / "budget-service"
    monkeypatch.syspath_prepend(str(service_path))
    monkeypatch.setenv("BUDGET_DB_PATH", str(tmp_path / "budgets.db"))
    monkeypatch.setenv("JWT_SECRET", token_hex(32))
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", token_hex(32))
    monkeypatch.setenv("TRANSACTION_SERVICE_URL", "http://transaction-service.test")

    from budget_service.main import app

    with TestClient(app) as test_client:
        with httpx.Client(
            base_url="http://transaction-service.test",
            transport=httpx.MockTransport(transaction_service),
        ) as transaction_client:
            app.state.transaction_service_client = transaction_client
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
def budget_input():
    return {"category_id": str(uuid4()), "month": "2026-11", "limit_cents": 1000}


def test_create_budget_with_existing_expenses(client, owner, budget_input, transaction_service):
    user_id, headers = owner
    transaction_service.return_value = httpx.Response(200, json={"total_cents": 1234})

    response = client.post(
        "/budgets", json={**budget_input, "user_id": str(uuid4())}, headers=headers
    )

    assert response.status_code == 201
    budget = response.json()
    assert UUID(budget["id"]).version == 4
    assert budget == {**budget_input, "id": budget["id"], "user_id": user_id, "spent_cents": 1234}
    assert client.get("/budgets", headers=headers).json() == [budget]

    transaction_service.assert_called_once()
    (request,) = transaction_service.call_args.args
    assert request.method == "GET"
    assert request.url.path == "/internal/expenses/total"
    assert dict(request.url.params) == {
        "user_id": user_id,
        "category_id": budget_input["category_id"],
        "month": budget_input["month"],
    }
    assert request.headers["X-Internal-Service-Secret"] == client.app.state.internal_service_secret
    assert "Authorization" not in request.headers


def test_create_budget_with_no_expenses(client, owner, budget_input):
    _, headers = owner

    response = client.post("/budgets", json=budget_input, headers=headers)

    assert response.status_code == 201
    assert response.json()["spent_cents"] == 0


def test_duplicate_monthly_budget(client, owner, budget_input, transaction_service):
    _, headers = owner
    assert client.post("/budgets", json=budget_input, headers=headers).status_code == 201
    transaction_service.side_effect = httpx.ConnectError("Unavailable in test")

    response = client.post("/budgets", json=budget_input, headers=headers)

    assert response.status_code == 409
    assert len(client.get("/budgets", headers=headers).json()) == 1
    transaction_service.assert_called_once()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("limit_cents", 0),
        ("limit_cents", -1),
        ("limit_cents", True),
        ("limit_cents", 1.5),
        ("limit_cents", "1000"),
        ("limit_cents", 2**63),
        ("month", "2026-1"),
        ("month", "2026-13"),
        ("month", "0000-01"),
        ("category_id", "invalid-uuid"),
    ],
)
def test_reject_invalid_budget_input(client, owner, budget_input, transaction_service, field, value):
    _, headers = owner

    response = client.post("/budgets", json={**budget_input, field: value}, headers=headers)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
    transaction_service.assert_not_called()


def test_missing_or_unauthorized_category_is_rejected(client, owner, budget_input, transaction_service):
    _, headers = owner
    transaction_service.return_value = httpx.Response(404)

    response = client.post("/budgets", json=budget_input, headers=headers)

    assert response.status_code == 404
    assert response.json() == {"detail": "Category not found."}
    assert client.get("/budgets", headers=headers).json() == []


def test_list_budgets_filters_by_owner_and_optional_month(client, owner, budget_input):
    _, headers = owner
    first = client.post("/budgets", json=budget_input, headers=headers)
    second = client.post("/budgets", json={**budget_input, "month": "2026-12"}, headers=headers)
    other_headers = user_headers(client, str(uuid4()))
    other = client.post(
        "/budgets", json={**budget_input, "category_id": str(uuid4())}, headers=other_headers
    )
    assert first.status_code == second.status_code == other.status_code == 201

    response = client.get("/budgets", headers=headers)
    assert response.status_code == 200
    assert response.json() == [second.json(), first.json()]
    assert client.get("/budgets", params={"month": "2026-11"}, headers=headers).json() == [first.json()]
    assert client.get("/budgets", params={"month": "2026-10"}, headers=headers).json() == []
    assert client.get("/budgets", headers=other_headers).json() == [other.json()]


@pytest.mark.parametrize("month", ["2026-13", "0000-01", ""])
def test_list_budgets_rejects_invalid_month(client, owner, month):
    _, headers = owner

    response = client.get("/budgets", params={"month": month}, headers=headers)

    assert response.status_code == 422


@pytest.mark.parametrize("authorization", [None, "Bearer invalid-token", "Basic credentials"])
def test_budget_routes_require_valid_bearer_token(client, budget_input, transaction_service, authorization):
    headers = {"Authorization": authorization} if authorization else {}
    for response in (
        client.get("/budgets", headers=headers),
        client.post("/budgets", json=budget_input, headers=headers),
    ):
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
    transaction_service.assert_not_called()


def test_budget_list_rejects_expired_token(client):
    headers = user_headers(client, str(uuid4()), expires_in=-60)

    assert client.get("/budgets", headers=headers).status_code == 401


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout])
def test_transaction_service_unavailable(client, owner, budget_input, transaction_service, error):
    _, headers = owner
    transaction_service.side_effect = error("Unavailable in test")

    response = client.post("/budgets", json=budget_input, headers=headers)

    assert response.status_code == 503
    assert response.json() == {"detail": "Could not retrieve expenses from the Transaction Service."}
    assert client.get("/budgets", headers=headers).json() == []


@pytest.mark.parametrize(
    ("upstream_status", "body", "expected"),
    [
        (500, {}, 503),
        (401, {}, 503),
        (200, {}, 503),
        (200, {"total_cents": -1}, 503),
        (200, {"total_cents": True}, 503),
        (200, {"total_cents": "1234"}, 503),
        (200, {"total_cents": 2**63}, 409),
    ],
)
def test_failed_expense_responses_do_not_create_budgets(
    client, owner, budget_input, transaction_service, upstream_status, body, expected
):
    _, headers = owner
    transaction_service.return_value = httpx.Response(upstream_status, json=body)

    response = client.post("/budgets", json=budget_input, headers=headers)

    assert response.status_code == expected
    assert client.get("/budgets", headers=headers).json() == []


def test_health(client, transaction_service):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    transaction_service.assert_not_called()


@pytest.fixture
def spending(client):
    from budget_service import spending

    return spending


def snapshot(category_id, amount, *, kind="expense", occurred_at="2026-11-01T00:00:00Z"):
    from budget_service.schemas import TransactionSnapshot

    return TransactionSnapshot(
        category_id=category_id, type=kind, amount_cents=amount, occurred_at=occurred_at
    )


def test_spending_percentage(spending):
    assert spending.spending_percentage(250, 1000) == 25.0
    assert spending.spending_percentage(1001, 1000) == pytest.approx(100.1)


@pytest.mark.parametrize(
    ("previous", "current", "limit", "expected"),
    [
        (799, 800, 1000, 80),
        (800, 999, 1000, None),
        (999, 1000, 1000, 100),
        (500, 1200, 1000, 100),
        (1000, 1100, 1000, None),
        (1100, 700, 1000, None),
        (0, 2, 3, None),
        (2, 3, 3, 100),
        (2**63 - 2, 2**63 - 1, 2**63 - 1, 100),
    ],
)
def test_threshold_crossing(spending, previous, current, limit, expected):
    assert spending.crossed_threshold(previous, current, limit) == expected


def test_event_updates_spending_and_deduplicates(client, owner, budget_input, spending):
    from budget_service.models import ProcessedEvent

    user_id, headers = owner
    budget = client.post("/budgets", json=budget_input, headers=headers).json()
    event_id = uuid4()
    expense = snapshot(budget_input["category_id"], 800)

    with Session(client.app.state.database_engine) as db:
        result = spending.apply_transaction_event(db, event_id, UUID(user_id), current=expense)
        repeated = spending.apply_transaction_event(db, event_id, UUID(user_id), current=expense)
        recorded_event = db.get(ProcessedEvent, str(event_id))
        assert recorded_event is not None and recorded_event.processed_at is not None

    assert result == [
        {
            "budget_id": budget["id"],
            "user_id": user_id,
            "month": "2026-11",
            "threshold": 80,
            "spent_cents": 800,
            "limit_cents": 1000,
        }
    ]
    assert repeated == []
    assert client.get("/budgets", headers=headers).json()[0]["spent_cents"] == 800


def test_event_ignores_income_and_allows_crossing_again(client, owner, budget_input, spending):
    user_id, headers = owner
    assert client.post("/budgets", json=budget_input, headers=headers).status_code == 201
    category_id = budget_input["category_id"]
    income = snapshot(category_id, 810, kind="income")
    expense = snapshot(category_id, 810)
    increased_expense = snapshot(category_id, 900)

    with Session(client.app.state.database_engine) as db:
        assert spending.apply_transaction_event(db, uuid4(), UUID(user_id), current=income) == []
        first = spending.apply_transaction_event(
            db, uuid4(), UUID(user_id), previous=income, current=expense
        )
        above = spending.apply_transaction_event(
            db, uuid4(), UUID(user_id), previous=expense, current=increased_expense
        )
        decrease = spending.apply_transaction_event(
            db, uuid4(), UUID(user_id), previous=increased_expense, current=income
        )
        again = spending.apply_transaction_event(
            db, uuid4(), UUID(user_id), previous=income, current=expense
        )

    assert first[0]["threshold"] == again[0]["threshold"] == 80
    assert above == decrease == []
    assert client.get("/budgets", headers=headers).json()[0]["spent_cents"] == 810


def test_event_moves_spending_between_categories_and_utc_months(
    client, owner, budget_input, spending, transaction_service
):
    user_id, headers = owner
    transaction_service.return_value = httpx.Response(200, json={"total_cents": 600})
    start = client.post("/budgets", json=budget_input, headers=headers).json()
    destination = {**budget_input, "category_id": str(uuid4()), "month": "2026-12"}
    transaction_service.return_value = httpx.Response(200, json={"total_cents": 0})
    end = client.post("/budgets", json=destination, headers=headers).json()
    previous = snapshot(start["category_id"], 600)
    current = snapshot(end["category_id"], 1000, occurred_at="2026-11-30T23:00:00-01:00")

    with Session(client.app.state.database_engine) as db:
        moved = spending.apply_transaction_event(
            db, uuid4(), UUID(user_id), previous=previous, current=current
        )

    assert [(result["budget_id"], result["threshold"]) for result in moved] == [(end["id"], 100)]
    budgets = client.get("/budgets", headers=headers).json()
    assert [(row["id"], row["spent_cents"]) for row in budgets] == [(end["id"], 1000), (start["id"], 0)]

    with Session(client.app.state.database_engine) as db:
        assert spending.apply_transaction_event(db, uuid4(), UUID(user_id), previous=current) == []

    assert all(row["spent_cents"] == 0 for row in client.get("/budgets", headers=headers).json())


def test_invalid_event_balance_rolls_back_all_changes(
    client, owner, budget_input, spending, transaction_service
):
    from budget_service.models import ProcessedEvent

    user_id, headers = owner
    transaction_service.return_value = httpx.Response(200, json={"total_cents": 100})
    start = client.post("/budgets", json=budget_input, headers=headers).json()
    transaction_service.return_value = httpx.Response(200, json={"total_cents": 2**63 - 1})
    end = client.post(
        "/budgets", json={**budget_input, "category_id": str(uuid4())}, headers=headers
    ).json()
    event_id = uuid4()

    with Session(client.app.state.database_engine) as db:
        with pytest.raises(ValueError, match="outside the supported range"):
            spending.apply_transaction_event(
                db,
                event_id,
                UUID(user_id),
                previous=snapshot(start["category_id"], 100),
                current=snapshot(end["category_id"], 1),
            )
        assert db.get(ProcessedEvent, str(event_id)) is None

    budgets = client.get("/budgets", headers=headers).json()
    assert {row["id"]: row["spent_cents"] for row in budgets} == {
        start["id"]: 100,
        end["id"]: 2**63 - 1,
    }


def test_event_without_matching_budget_does_not_change_another_user(
    client, owner, budget_input, spending
):
    from budget_service.models import ProcessedEvent

    _, headers = owner
    assert client.post("/budgets", json=budget_input, headers=headers).status_code == 201
    event_id = uuid4()

    with Session(client.app.state.database_engine) as db:
        assert spending.apply_transaction_event(
            db, event_id, uuid4(), current=snapshot(budget_input["category_id"], 800)
        ) == []
        assert db.get(ProcessedEvent, str(event_id)) is not None

    assert client.get("/budgets", headers=headers).json()[0]["spent_cents"] == 0


def test_empty_or_negative_event_is_rejected(client, owner, budget_input, spending):
    from budget_service.models import ProcessedEvent

    user_id, headers = owner
    assert client.post("/budgets", json=budget_input, headers=headers).status_code == 201
    event_id = uuid4()

    with Session(client.app.state.database_engine) as db:
        with pytest.raises(ValueError, match="needs a previous or current value"):
            spending.apply_transaction_event(db, event_id, UUID(user_id))
        with pytest.raises(ValueError, match="outside the supported range"):
            spending.apply_transaction_event(
                db, event_id, UUID(user_id), previous=snapshot(budget_input["category_id"], 100)
            )
        assert db.get(ProcessedEvent, str(event_id)) is None

    assert client.get("/budgets", headers=headers).json()[0]["spent_cents"] == 0


def created_message(user_id, category_id, event_id=None):
    import json
    from types import SimpleNamespace

    return SimpleNamespace(
        type="TransactionCreated",
        routing_key="transaction.created",
        body=json.dumps({
            "event_id": str(event_id or uuid4()), "transaction_id": str(uuid4()),
            "user_id": user_id, "category_id": category_id, "type": "expense",
            "amount_cents": 800, "occurred_at": "2026-11-17T00:00:00Z",
        }).encode(),
    )


def test_authoritative_total_does_not_double_count_initial_expenses(
    client, owner, budget_input, transaction_service
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from budget_service.events import handle_transaction_message

    user_id, headers = owner
    transaction_service.return_value = httpx.Response(200, json={"total_cents": 800})
    assert client.post("/budgets", json=budget_input, headers=headers).status_code == 201
    exchange = SimpleNamespace(publish=AsyncMock())
    client.app.state.event_exchange = exchange
    message = created_message(user_id, budget_input["category_id"])

    client.portal.call(handle_transaction_message, client.app, message)
    client.portal.call(handle_transaction_message, client.app, message)

    assert client.get("/budgets", headers=headers).json()[0]["spent_cents"] == 800
    exchange.publish.assert_not_awaited()


def test_authoritative_processing_retries_failed_alert_with_stable_id(
    client, owner, budget_input, transaction_service
):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from budget_service.events import handle_transaction_message
    from budget_service.models import ProcessedEvent

    user_id, headers = owner
    assert client.post("/budgets", json=budget_input, headers=headers).status_code == 201
    transaction_service.return_value = httpx.Response(200, json={"total_cents": 800})
    exchange = SimpleNamespace(publish=AsyncMock(side_effect=ConnectionError("Confirm lost")))
    client.app.state.event_exchange = exchange
    event_id = uuid4()
    message = created_message(user_id, budget_input["category_id"], event_id)

    with pytest.raises(ConnectionError):
        client.portal.call(handle_transaction_message, client.app, message)
    assert client.get("/budgets", headers=headers).json()[0]["spent_cents"] == 0
    with Session(client.app.state.database_engine) as db:
        assert db.get(ProcessedEvent, str(event_id)) is None
    first_alert = json.loads(exchange.publish.await_args.args[0].body)
    exchange.publish.side_effect = None

    client.portal.call(handle_transaction_message, client.app, message)

    second_alert = json.loads(exchange.publish.await_args.args[0].body)
    assert first_alert == second_alert
    assert second_alert["threshold"] == 80
    assert client.get("/budgets", headers=headers).json()[0]["spent_cents"] == 800
    exchange.publish.reset_mock()
    client.portal.call(handle_transaction_message, client.app, message)
    exchange.publish.assert_not_awaited()
