import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from anyio import CancelScope
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake

SERVICE_DEFAULTS = {
    "user": ("USER_SERVICE_URL", "http://127.0.0.1:8001"),
    "transaction": ("TRANSACTION_SERVICE_URL", "http://127.0.0.1:8002"),
    "budget": ("BUDGET_SERVICE_URL", "http://127.0.0.1:8003"),
    "notification": ("NOTIFICATION_SERVICE_URL", "http://127.0.0.1:8004"),
}
HOP_BY_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
}
CLIENT_DIRECTORY = Path(__file__).resolve().parents[1] / "client"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    service_urls = {}
    for service, (setting, default) in SERVICE_DEFAULTS.items():
        url = httpx.URL(os.getenv(setting) or default)
        if url.scheme not in ("http", "https") or not url.host:
            raise ValueError(f"{setting} must be an HTTP or HTTPS service origin.")
        service_urls[service] = url
    app.state.service_urls = service_urls
    async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, trust_env=False) as client:
        app.state.http_client = client
        yield


app = FastAPI(title="SpendWise API Gateway", lifespan=lifespan, redirect_slashes=False)


@app.get("/", include_in_schema=False)
def frontend() -> FileResponse:
    return FileResponse(CLIENT_DIRECTORY / "index.html")


@app.get("/style.css", include_in_schema=False)
def frontend_styles() -> FileResponse:
    return FileResponse(CLIENT_DIRECTORY / "style.css")


@app.get("/app.js", include_in_schema=False)
def frontend_script() -> FileResponse:
    return FileResponse(CLIENT_DIRECTORY / "app.js", media_type="text/javascript")


def forwarded_headers(headers: httpx.Headers, *, drop_host: bool = False) -> list[tuple[bytes, bytes]]:
    blocked = HOP_BY_HOP_HEADERS.copy()
    for name in headers.get("connection", "").split(","):
        blocked.add(name.strip().lower())
    if drop_host:
        blocked.add("host")
    forwarded = []
    for name, value in headers.raw:
        if name.decode("ascii").lower() not in blocked:
            forwarded.append((name, value))
    return forwarded


@app.post("/auth/register", name="user")
@app.post("/auth/login", name="user")
@app.get("/users/me", name="user")
@app.get("/categories", name="transaction")
@app.post("/categories", name="transaction")
@app.get("/transactions", name="transaction")
@app.post("/transactions", name="transaction")
@app.put("/transactions/{id}", name="transaction")
@app.delete("/transactions/{id}", name="transaction")
@app.get("/budgets", name="budget")
@app.post("/budgets", name="budget")
@app.get("/notifications", name="notification")
@app.patch("/notifications/{id}/read", name="notification")
async def forward_request(request: Request) -> Response:
    service = request.scope["route"].name
    raw_path = request.scope["raw_path"]
    query = request.scope["query_string"]
    if query:
        raw_path += b"?" + query
    target = request.app.state.service_urls[service].copy_with(raw_path=raw_path)
    headers = forwarded_headers(httpx.Headers(request.headers.raw), drop_host=True)
    try:
        async with request.app.state.http_client.stream(
            request.method, target, headers=headers, content=await request.body()
        ) as downstream:
            chunks = []
            async for chunk in downstream.aiter_raw():
                chunks.append(chunk)
            content = b"".join(chunks)
            response = Response(content=content, status_code=downstream.status_code)
            response.raw_headers = forwarded_headers(downstream.headers)
            return response
    except httpx.RequestError:
        return JSONResponse(
            status_code=503, content={"detail": f"{service.title()} Service is unavailable."}
        )


async def client_to_service(client: WebSocket, service) -> tuple[int, str]:
    try:
        while True:
            message = await client.receive()
            if message["type"] == "websocket.disconnect":
                return message.get("code", 1000), message.get("reason", "")
            if message.get("text") is not None:
                await service.send(message["text"])
            else:
                await service.send(message["bytes"])
    except ConnectionClosed:
        return service.close_code or 1011, service.close_reason or ""


async def service_to_client(client: WebSocket, service) -> tuple[int, str]:
    try:
        async for message in service:
            if isinstance(message, str):
                await client.send_text(message)
            else:
                await client.send_bytes(message)
    except ConnectionClosed:
        pass
    return service.close_code or 1000, service.close_reason or ""


@app.websocket("/ws/notifications")
async def websocket_notifications(websocket: WebSocket) -> None:
    notification_url = websocket.app.state.service_urls["notification"]
    scheme = "wss" if notification_url.scheme == "https" else "ws"
    target = notification_url.copy_with(scheme=scheme, path="/ws/notifications")
    accepted = False
    try:
        async with connect(str(target), open_timeout=5.0, proxy=None) as service:
            await websocket.accept()
            accepted = True
            tasks = [
                asyncio.create_task(client_to_service(websocket, service)),
                asyncio.create_task(service_to_client(websocket, service)),
            ]
            try:
                done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                code, reason = next(iter(done)).result()
            finally:
                with CancelScope(shield=True):
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
            if code in (1005, 1006, 1015):
                code = 1011
            await service.close(code=code, reason=reason)
            await websocket.close(code=code, reason=reason)
    except (OSError, TimeoutError, InvalidHandshake):
        if not accepted:
            await websocket.send_denial_response(
                JSONResponse(status_code=503, content={"detail": "Notification Service is unavailable."})
            )
        else:
            await websocket.close(code=1011, reason="Notification Service connection failed.")
    except (WebSocketDisconnect, RuntimeError):
        # The client may already have closed while a relay was sending.
        pass


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
