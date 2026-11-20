import asyncio

from fastapi import WebSocket, WebSocketDisconnect


class ConnectionManager:
    def __init__(self) -> None:
        self.connections: dict[str, dict[WebSocket, asyncio.Lock]] = {}

    def connect(self, user_id: str, websocket: WebSocket) -> asyncio.Lock:
        lock = asyncio.Lock()
        self.connections.setdefault(user_id, {})[websocket] = lock
        return lock

    def disconnect(self, user_id: str, websocket: WebSocket) -> None:
        connections = self.connections.get(user_id)
        if connections is None:
            return
        connections.pop(websocket, None)
        if not connections:
            self.connections.pop(user_id, None)

    async def send(self, user_id: str, payload: dict) -> None:
        connections = list(self.connections.get(user_id, {}).items())
        for websocket, lock in connections:
            try:
                async with lock:
                    await asyncio.wait_for(websocket.send_json(payload), timeout=5.0)
            except (WebSocketDisconnect, OSError, RuntimeError, TimeoutError):
                self.disconnect(user_id, websocket)
                try:
                    await asyncio.wait_for(websocket.close(), timeout=5.0)
                except (WebSocketDisconnect, OSError, RuntimeError, TimeoutError):
                    pass
