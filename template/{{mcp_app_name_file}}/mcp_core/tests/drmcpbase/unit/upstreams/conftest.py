# Copyright 2026 DataRobot, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""In-process upstream MCP servers for the proxy tests.

:func:`serve` runs a FastMCP server's HTTP app in this process and returns an httpx
transport to it, so an ``UpstreamProvider`` calls it over real MCP-over-HTTP without a
socket. The app records every request's headers and can require a bearer token.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from dataclasses import field
from typing import Any

import httpx2
from fastmcp import FastMCP
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.responses import Response


@dataclass
class Upstream:
    """What an in-process upstream saw."""

    transport: httpx2.AsyncBaseTransport
    headers: list[dict[str, str]] = field(default_factory=list)
    accepted_tokens: set[str] | None = None

    @property
    def authorizations(self) -> list[str | None]:
        return [h.get("authorization") for h in self.headers]


@asynccontextmanager
async def serve(
    mcp: FastMCP, *, accepted_tokens: set[str] | None = None
) -> AsyncIterator[Upstream]:
    """Run *mcp* in-process; with *accepted_tokens*, any other bearer token gets a 401."""
    app = mcp.http_app(path="/mcp")
    upstream = Upstream(transport=httpx2.ASGITransport(app=app), accepted_tokens=accepted_tokens)

    class Gate(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            upstream.headers.append({k.lower(): v for k, v in request.headers.items()})
            if upstream.accepted_tokens is not None:
                token = request.headers.get("authorization", "").removeprefix("Bearer ")
                if token not in upstream.accepted_tokens:
                    return JSONResponse({"error": "invalid_token"}, status_code=401)
            return await call_next(request)

    app.add_middleware(Gate)
    async with app.router.lifespan_context(app):
        yield upstream
