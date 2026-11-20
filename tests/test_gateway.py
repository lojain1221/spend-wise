import asyncio
import gzip
from contextlib import asynccontextmanager
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect


@pytest.fixture
def downstream():
    return Mock(return_value=httpx.Response(
        200, stream=httpx.ByteStream(b'{"source":"downstream"}'),
        headers={"content-type": "application/json"},
    ))


@pytest.fixture
def client(monkeypatch, downstream):
    from gateway.main import app

    for service, port in (("user", 8001), ("transaction", 8002), ("budget", 8003), ("notification", 8004)):
        monkeypatch.setenv(f"{service.upper()}_SERVICE_URL", f"http://{service}.test:{port}")
    with TestClient(app) as test_client:
        transport_client = httpx.AsyncClient(transport=httpx.MockTransport(downstream))
        app.state.http_client = transport_client
        try:
            yield test_client
        finally:
            test_client.portal.call(transport_client.aclose)


@pytest.mark.parametrize(
    ("method", "path", "host"),
    [
        ("POST", "/auth/register", "user.test"),
        ("POST", "/auth/login", "user.test"),
        ("GET", "/users/me", "user.test"),
        ("GET", "/categories", "transaction.test"),
        ("POST", "/categories", "transaction.test"),
        ("GET", "/transactions", "transaction.test"),
        ("POST", "/transactions", "transaction.test"),
        ("PUT", "/transactions/record-id", "transaction.test"),
        ("DELETE", "/transactions/record-id", "transaction.test"),
        ("GET", "/budgets", "budget.test"),
        ("POST", "/budgets", "budget.test"),
        ("GET", "/notifications", "notification.test"),
        ("PATCH", "/notifications/record-id/read", "notification.test"),
    ],
)
def test_explicit_public_routes_forward_method_body_query_and_auth(client, downstream, method, path, host):
    body = b'{"example": "raw body"}'
    response = client.request(
        method, f"{path}?month=2026-11&tag=a&tag=b",
        content=body, headers={"Authorization": "Bearer unchanged-token", "Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.content == b'{"source":"downstream"}'
    downstream.assert_called_once()
    (request,) = downstream.call_args.args
    assert request.method == method
    assert request.url.host == host
    assert request.url.path == path
    assert request.url.query == b"month=2026-11&tag=a&tag=b"
    assert request.content == body
    assert request.headers["Authorization"] == "Bearer unchanged-token"
    assert request.headers["host"].startswith(host)


@pytest.mark.parametrize(
    "path",
    [
        "/internal/users/any-id", "/internal/expenses/total",
        "/user-service/internal/users/any-id", "/transactions/internal/users/any-id",
        "/notifications/any-id", "/health/internal", "/unknown",
    ],
)
def test_unlisted_paths_are_blocked(client, downstream, path):
    response = client.get(path, headers={"X-Internal-Service-Secret": "not-forwarded"})

    assert response.status_code == 404
    downstream.assert_not_called()


def test_unlisted_methods_are_blocked(client, downstream):
    assert client.delete("/categories").status_code == 405
    assert client.post("/users/me").status_code == 405
    downstream.assert_not_called()


@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        (401, b'{"detail":"Invalid token."}'),
        (404, b'{"detail":"Not found."}'),
        (422, b'{"detail":[{"loc":["body","amount_cents"],"msg":"Invalid"}]}'),
        (503, b'{"detail":{"committed":true,"transaction_id":"saved-id"}}'),
    ],
)
def test_downstream_errors_are_preserved(client, downstream, status_code, body):
    downstream.return_value = httpx.Response(
        status_code, stream=httpx.ByteStream(body),
        headers={"content-type": "application/json", "www-authenticate": "Bearer"},
    )

    response = client.post("/transactions", content=b"{invalid-json")

    assert response.status_code == status_code
    assert response.content == body
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
def test_unavailable_service_returns_clear_503(client, downstream, failure):
    downstream.side_effect = failure("Downstream unavailable")

    response = client.get("/budgets")

    assert response.status_code == 503
    assert response.json() == {"detail": "Budget Service is unavailable."}


def test_binary_and_compressed_responses_and_duplicate_headers(client, downstream):
    raw = b"notification bytes\x00\xff"
    compressed = gzip.compress(raw)
    downstream.return_value = httpx.Response(
        200, stream=httpx.ByteStream(compressed),
        headers=[
            ("content-type", "application/octet-stream"), ("content-encoding", "gzip"),
            ("content-length", str(len(compressed))),
            ("set-cookie", "first=1"), ("set-cookie", "second=2"),
            ("connection", "x-private"), ("x-private", "removed"),
        ],
    )

    response = client.get(
        "/notifications", headers={"connection": "x-request-private", "x-request-private": "removed"}
    )

    assert response.content == raw
    assert response.headers["content-encoding"] == "gzip"
    assert response.headers.get_list("set-cookie") == ["first=1", "second=2"]
    assert "x-private" not in response.headers and "connection" not in response.headers
    (request,) = downstream.call_args.args
    assert "x-request-private" not in request.headers
    assert request.headers.get("connection") != "x-request-private"


def test_gateway_health_is_local(client, downstream):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    downstream.assert_not_called()


class FakeNotificationSocket:
    def __init__(self):
        self.messages = asyncio.Queue()
        self.sent = []
        self.close_code = None
        self.close_reason = None
        self.on_send = None

    async def send(self, message):
        self.sent.append(message)
        if self.on_send:
            await self.on_send(message)

    async def close(self, code=1000, reason=""):
        if self.close_code is None:
            self.close_code, self.close_reason = code, reason
            await self.messages.put(None)

    async def __aiter__(self):
        while True:
            message = await self.messages.get()
            if message is None:
                return
            yield message


@pytest.fixture
def notification_socket(client, monkeypatch):
    from gateway import main

    socket = FakeNotificationSocket()

    @asynccontextmanager
    async def fake_connect(url, **kwargs):
        assert url == "ws://notification.test:8004/ws/notifications"
        assert kwargs["proxy"] is None
        try:
            yield socket
        finally:
            await socket.close()

    monkeypatch.setattr(main, "connect", fake_connect)
    return socket


def test_websocket_forwards_first_message_notifications_and_binary(client, notification_socket):
    authentication = '{"token":"passed-through-without-decoding"}'

    async def answer(message):
        reply = b"service-binary" if isinstance(message, bytes) else '{"type":"authenticated"}'
        await notification_socket.messages.put(reply)

    notification_socket.on_send = answer
    with client.websocket_connect("/ws/notifications") as websocket:
        websocket.send_text(authentication)
        assert websocket.receive_text() == '{"type":"authenticated"}'
        notification = '{"type":"notification","notification":{"id":"saved-notification"}}'
        client.portal.call(notification_socket.messages.put, notification)
        assert websocket.receive_text() == notification
        websocket.send_bytes(b"client-binary")
        assert websocket.receive_bytes() == b"service-binary"

    assert notification_socket.sent == [authentication, b"client-binary"]
    assert notification_socket.close_code == 1000


@pytest.mark.parametrize("token", ["invalid-token", "expired-token", ""])
def test_websocket_preserves_downstream_authentication_rejection(client, notification_socket, token):
    import json

    async def reject(message):
        await notification_socket.close(1008, "Valid authentication required.")

    notification_socket.on_send = reject
    with client.websocket_connect("/ws/notifications") as websocket:
        first_message = json.dumps({"token": token})
        websocket.send_text(first_message)
        with pytest.raises(WebSocketDisconnect) as closed:
            websocket.receive_text()
        assert closed.value.code == 1008

    assert notification_socket.sent == [first_message]


def test_websocket_preserves_service_close_code(client, notification_socket):
    with client.websocket_connect("/ws/notifications") as websocket:
        client.portal.call(notification_socket.close, 1001, "Service shutdown")
        with pytest.raises(WebSocketDisconnect) as closed:
            websocket.receive_text()
        assert closed.value.code == 1001
        assert closed.value.reason == "Service shutdown"


def test_websocket_unavailable_service_rejects_upgrade(client, monkeypatch):
    from gateway import main

    @asynccontextmanager
    async def unavailable(*args, **kwargs):
        raise OSError("Notification Service is down")
        yield

    monkeypatch.setattr(main, "connect", unavailable)
    with pytest.raises(WebSocketDenialResponse) as denied:
        with client.websocket_connect("/ws/notifications"):
            pass

    assert denied.value.status_code == 503
    assert denied.value.json() == {"detail": "Notification Service is unavailable."}


@pytest.mark.parametrize(
    ("path", "media_type", "marker"),
    [
        ("/", "text/html", b"SpendWise"),
        ("/style.css", "text/css", b".workspace"),
        ("/app.js", "text/javascript", b"parseAmountToCents"),
    ],
)
def test_frontend_assets_are_served_locally(client, downstream, path, media_type, marker):
    response = client.get(path)

    assert response.status_code == 200
    assert media_type in response.headers["content-type"]
    assert marker in response.content
    downstream.assert_not_called()


@pytest.mark.parametrize("path", ["/DEFENSE_GUIDE.md", "/.env.rabbitmq", "/client/app.js"])
def test_static_serving_does_not_expose_project_files(client, downstream, path):
    assert client.get(path).status_code == 404
    downstream.assert_not_called()
