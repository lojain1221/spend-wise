import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_hex
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RABBITMQ_URL", "")
    service_path = Path(__file__).resolve().parents[1] / "services" / "notification-service"
    monkeypatch.syspath_prepend(str(service_path))
    monkeypatch.setenv("NOTIFICATION_DB_PATH", str(tmp_path / "notifications.db"))
    monkeypatch.setenv("JWT_SECRET", token_hex(32))

    from notification_service.main import app

    with TestClient(app) as test_client:
        yield test_client


def access_token(client, user_id, *, expires_in=3600):
    return jwt.encode(
        {"sub": user_id, "exp": datetime.now(UTC) + timedelta(seconds=expires_in)},
        client.app.state.jwt_secret,
        algorithm="HS256",
    )


@pytest.fixture
def owner(client):
    user_id = str(uuid4())
    return user_id, {"Authorization": f"Bearer {access_token(client, user_id)}"}


@pytest.fixture
def budget_event(client, owner):
    from notification_service.schemas import BudgetThresholdReached

    user_id, _ = owner
    return BudgetThresholdReached(
        event_id=uuid4(),
        budget_id=uuid4(),
        user_id=user_id,
        month="2026-11",
        threshold=80,
        spent_cents=800,
        limit_cents=1000,
    )


def process_event(client, event):
    from notification_service.processing import process_budget_event

    return client.portal.call(
        process_budget_event, event, client.app.state.database_engine, client.app.state.connections
    )


@pytest.mark.parametrize(
    ("threshold", "spent", "kind"),
    [(80, 800, "budget_warning"), (100, 1234, "budget_limit_reached")],
)
def test_create_notifications_for_both_thresholds(client, owner, budget_event, threshold, spent, kind):
    _, headers = owner
    event = budget_event.model_copy(update={"threshold": threshold, "spent_cents": spent})

    notification = process_event(client, event)

    assert notification.kind == kind
    assert str(threshold) + "%" in notification.message
    assert "2026-11" in notification.message
    assert f"EUR {spent // 100}.{spent % 100:02d} of EUR 10.00" in notification.message
    response = client.get("/notifications", headers=headers)
    assert response.status_code == 200
    assert response.json() == [notification.model_dump(mode="json")]
    assert response.json()[0]["read_at"] is None
    assert datetime.fromisoformat(response.json()[0]["created_at"]).utcoffset() == timedelta(0)


def test_duplicate_events_create_one_notification(client, owner, budget_event):
    _, headers = owner
    first = process_event(client, budget_event)

    assert process_event(client, budget_event) is None
    assert client.get("/notifications", headers=headers).json() == [first.model_dump(mode="json")]


def test_concurrent_duplicate_events_are_deduplicated(client, owner, budget_event):
    from notification_service.processing import process_budget_event

    _, headers = owner

    async def process_twice():
        return await asyncio.gather(
            process_budget_event(
                budget_event, client.app.state.database_engine, client.app.state.connections
            ),
            process_budget_event(
                budget_event, client.app.state.database_engine, client.app.state.connections
            ),
        )

    results = client.portal.call(process_twice)

    assert sum(result is not None for result in results) == 1
    assert len(client.get("/notifications", headers=headers).json()) == 1


def test_notifications_are_newest_first_and_scoped_to_user(client, owner, budget_event):
    _, headers = owner
    older = process_event(client, budget_event)
    newer = process_event(client, budget_event.model_copy(update={"event_id": uuid4(), "threshold": 100}))
    other_user = str(uuid4())
    other = process_event(
        client, budget_event.model_copy(update={"event_id": uuid4(), "user_id": other_user})
    )
    other_headers = {"Authorization": f"Bearer {access_token(client, other_user)}"}

    assert client.get("/notifications", headers=headers).json() == [
        newer.model_dump(mode="json"), older.model_dump(mode="json")
    ]
    assert client.get("/notifications", headers=other_headers).json() == [other.model_dump(mode="json")]


def test_mark_read_preserves_original_timestamp(client, owner, budget_event):
    _, headers = owner
    notification = process_event(client, budget_event)
    url = f"/notifications/{notification.id}/read"

    first = client.patch(url, headers=headers)
    assert first.status_code == 200
    assert first.json()["read_at"] is not None
    assert datetime.fromisoformat(first.json()["read_at"]).utcoffset() == timedelta(0)
    repeated = client.patch(url, headers=headers)

    assert repeated.json() == first.json()
    assert client.get("/notifications", headers=headers).json() == [first.json()]


def test_mark_read_rejects_foreign_and_missing_notifications(client, owner, budget_event):
    _, headers = owner
    notification = process_event(client, budget_event)
    other_headers = {"Authorization": f"Bearer {access_token(client, str(uuid4()))}"}

    assert client.patch(
        f"/notifications/{notification.id}/read", headers=other_headers
    ).status_code == 404
    assert client.patch(f"/notifications/{uuid4()}/read", headers=headers).status_code == 404
    assert client.get("/notifications", headers=headers).json()[0]["read_at"] is None


@pytest.mark.parametrize("authorization", [None, "Bearer invalid-token", "Basic credentials"])
def test_rest_routes_require_authentication(client, authorization):
    headers = {"Authorization": authorization} if authorization else {}
    for response in (
        client.get("/notifications", headers=headers),
        client.patch(f"/notifications/{uuid4()}/read", headers=headers),
    ):
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"


def test_rest_rejects_expired_token(client):
    headers = {"Authorization": f"Bearer {access_token(client, str(uuid4()), expires_in=-60)}"}
    assert client.get("/notifications", headers=headers).status_code == 401


@pytest.mark.parametrize(
    "message",
    [{}, {"token": ""}, {"token": 123}, {"token": "invalid-token"}, "invalid-shape"],
)
def test_websocket_rejects_invalid_first_message(client, message):
    with client.websocket_connect("/ws/notifications") as websocket:
        websocket.send_json(message)
        with pytest.raises(WebSocketDisconnect) as closed:
            websocket.receive_json()
        assert closed.value.code == 1008

    assert client.app.state.connections.connections == {}


def test_websocket_rejects_expired_token(client):
    with client.websocket_connect("/ws/notifications") as websocket:
        websocket.send_json({"token": access_token(client, str(uuid4()), expires_in=-60)})
        with pytest.raises(WebSocketDisconnect) as closed:
            websocket.receive_json()
        assert closed.value.code == 1008


def test_websocket_rejects_malformed_json_and_binary(client):
    for binary in (False, True):
        with client.websocket_connect("/ws/notifications") as websocket:
            if binary:
                websocket.send_bytes(b"invalid-first-message")
            else:
                websocket.send_text("{broken")
            with pytest.raises(WebSocketDisconnect) as closed:
                websocket.receive_json()
            assert closed.value.code == 1008


def test_no_delivery_before_websocket_authentication(client, owner, budget_event):
    user_id, headers = owner
    with client.websocket_connect("/ws/notifications") as websocket:
        missed = process_event(client, budget_event)
        assert client.app.state.connections.connections == {}
        websocket.send_json({"token": access_token(client, user_id)})
        assert websocket.receive_json() == {"type": "authenticated"}

        current = process_event(client, budget_event.model_copy(update={"event_id": uuid4()}))
        assert websocket.receive_json() == {
            "type": "notification", "notification": current.model_dump(mode="json")
        }

    assert client.get("/notifications", headers=headers).json() == [
        current.model_dump(mode="json"), missed.model_dump(mode="json")
    ]


def test_websocket_targets_user_and_supports_multiple_connections(client, owner, budget_event, monkeypatch):
    user_id, _ = owner
    other_user = str(uuid4())
    manager = client.app.state.connections
    with (
        client.websocket_connect("/ws/notifications") as first,
        client.websocket_connect("/ws/notifications") as second,
        client.websocket_connect("/ws/notifications") as other,
    ):
        first.send_json({"token": access_token(client, user_id)})
        second.send_json({"token": access_token(client, user_id)})
        other.send_json({"token": access_token(client, other_user)})
        for websocket in (first, second, other):
            assert websocket.receive_json() == {"type": "authenticated"}
        assert len(manager.connections[user_id]) == 2
        (other_server_socket,) = manager.connections[other_user]
        other_send = AsyncMock(wraps=other_server_socket.send_json)
        monkeypatch.setattr(other_server_socket, "send_json", other_send)

        saved = process_event(client, budget_event)
        expected = {"type": "notification", "notification": saved.model_dump(mode="json")}
        assert first.receive_json() == second.receive_json() == expected
        other_send.assert_not_awaited()

        other_saved = process_event(
            client, budget_event.model_copy(update={"event_id": uuid4(), "user_id": other_user})
        )
        assert other.receive_json()["notification"]["id"] == other_saved.id

    assert manager.connections == {}


def test_duplicate_event_is_not_sent_twice(client, owner, budget_event, monkeypatch):
    user_id, _ = owner
    with client.websocket_connect("/ws/notifications") as websocket:
        websocket.send_json({"token": access_token(client, user_id)})
        assert websocket.receive_json() == {"type": "authenticated"}
        (server_socket,) = client.app.state.connections.connections[user_id]
        send = AsyncMock(wraps=server_socket.send_json)
        monkeypatch.setattr(server_socket, "send_json", send)

        saved = process_event(client, budget_event)
        assert websocket.receive_json()["notification"]["id"] == saved.id
        assert process_event(client, budget_event) is None
        assert send.await_count == 1


def test_disconnect_keeps_other_user_connection_and_offline_notifications(client, owner, budget_event):
    user_id, headers = owner
    with client.websocket_connect("/ws/notifications") as remaining:
        remaining.send_json({"token": access_token(client, user_id)})
        assert remaining.receive_json() == {"type": "authenticated"}
        with client.websocket_connect("/ws/notifications") as closing:
            closing.send_json({"token": access_token(client, user_id)})
            assert closing.receive_json() == {"type": "authenticated"}
        assert len(client.app.state.connections.connections[user_id]) == 1
        saved = process_event(client, budget_event)
        assert remaining.receive_json()["notification"]["id"] == saved.id

    assert client.app.state.connections.connections == {}
    missed = process_event(client, budget_event.model_copy(update={"event_id": uuid4()}))
    assert client.get("/notifications", headers=headers).json()[0]["id"] == missed.id


def test_delivery_failure_preserves_notification_and_prunes_socket(client, owner, budget_event, monkeypatch):
    from notification_service.models import Notification

    user_id, headers = owner
    with client.websocket_connect("/ws/notifications") as websocket:
        websocket.send_json({"token": access_token(client, user_id)})
        assert websocket.receive_json() == {"type": "authenticated"}
        (server_socket,) = client.app.state.connections.connections[user_id]

        async def failed_send(payload):
            with Session(client.app.state.database_engine) as db:
                assert db.scalar(select(Notification.id).where(
                    Notification.event_id == str(budget_event.event_id)
                )) is not None
            raise WebSocketDisconnect(1006)

        monkeypatch.setattr(server_socket, "send_json", failed_send)
        saved = process_event(client, budget_event)

        assert saved is not None
        assert client.app.state.connections.connections == {}
        assert client.get("/notifications", headers=headers).json()[0]["id"] == saved.id


def test_event_validation(client, budget_event):
    from notification_service.schemas import BudgetThresholdReached

    for changes in ({"threshold": 90}, {"month": "0000-11"}, {"limit_cents": 0}):
        with pytest.raises(ValidationError):
            BudgetThresholdReached.model_validate({**budget_event.model_dump(), **changes})


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_budget_message_consumer_reuses_processor_and_deduplicates(client, owner, budget_event):
    from types import SimpleNamespace
    from notification_service.events import handle_budget_message

    _, headers = owner
    message = SimpleNamespace(
        type="BudgetThresholdReached", routing_key="budget.threshold_reached",
        body=budget_event.model_dump_json().encode(),
    )

    client.portal.call(handle_budget_message, client.app, message)
    client.portal.call(handle_budget_message, client.app, message)

    assert len(client.get("/notifications", headers=headers).json()) == 1
