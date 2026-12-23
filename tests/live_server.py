"""The real HTTP app on a free port of this machine, for tests that connect like a client."""

from __future__ import annotations

import http.client
import json
import threading
from typing import Any

import uvicorn

from bec_mcp_server.app import build_app
from bec_mcp_server.settings import Settings
from bec_mcp_server.transport import http_app

TOKEN = "s3cret-token"

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "curl", "version": "0"},
    },
}


class LiveServer:
    """The real HTTP app (SDK transport security behind the bearer check) on a free port."""

    def __init__(self, settings: Settings, *, connection: Any = None) -> None:
        app = build_app(settings, connection=connection)
        config = uvicorn.Config(
            http_app(app.server, settings), host="127.0.0.1", port=0, log_level="warning"
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        for _ in range(500):
            if self.server.started:
                break
            threading.Event().wait(0.01)
        assert self.server.started
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(5)

    def post(self, *, host: str, token: str | None = TOKEN, origin: str | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        connection.putrequest("POST", "/mcp", skip_host=True, skip_accept_encoding=True)
        headers = {
            "Host": host,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if origin is not None:
            headers["Origin"] = origin
        body = json.dumps(INITIALIZE).encode()
        headers["Content-Length"] = str(len(body))
        for key, value in headers.items():
            connection.putheader(key, value)
        connection.endheaders(body)
        response = connection.getresponse()
        status, text = response.status, response.read().decode()
        connection.close()
        return status, text
