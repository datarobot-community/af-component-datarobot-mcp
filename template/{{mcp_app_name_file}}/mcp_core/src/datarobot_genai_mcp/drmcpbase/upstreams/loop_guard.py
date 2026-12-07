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

"""``ProxyLoopGuard``: refuse a request that is going round in circles.

A FastMCP middleware for every server that takes part in proxying: Global MCP's two
routes and user MCPs. On ``tools/call`` and ``tools/list`` it reads the chain the request
came through (``x-datarobot-mcp-via`` and ``_meta``) and refuses at once when this server
is already in it, when it is longer than ``MCP_PROXY_MAX_HOPS``, or when its deadline has
passed. Otherwise it makes the chain the current one, so outbound calls made while
serving the request extend it (``proxy_chain.outbound_headers()``, ``outbound_meta()``).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import mcp.types
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import CallNext
from fastmcp.server.middleware import Middleware
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools import ToolResult

from datarobot_genai_mcp.drmcpbase.upstreams.results import tool_error_result
from datarobot_genai_mcp.drmcputils import proxy_chain
from datarobot_genai_mcp.drmcputils.proxy_chain import InboundChain
from datarobot_genai_mcp.drmcputils.proxy_chain import ProxyLoopError

logger = logging.getLogger(__name__)


def _request_meta(context: MiddlewareContext[Any]) -> Mapping[str, Any]:
    """Return the request's ``_meta`` as a plain mapping (MCP keeps unknown keys as extras).

    FastMCP keeps it on the request context; the parsed params carry it only sometimes.
    """
    fastmcp_context = context.fastmcp_context
    request_context = getattr(fastmcp_context, "request_context", None) if fastmcp_context else None
    for meta in (getattr(request_context, "meta", None), getattr(context.message, "meta", None)):
        if meta is None:
            continue
        if isinstance(meta, Mapping):
            return meta
        dumped = meta.model_dump(by_alias=True, exclude_none=True)
        if isinstance(dumped, dict):
            return dumped
    return {}


def _request_headers() -> dict[str, str]:
    try:
        return get_http_headers(include_all=True)
    except RuntimeError:
        return {}


class ProxyLoopGuard(Middleware):
    """Refuses looping requests and keeps the chain for outbound calls.

    *self_id* is this server's (or route's) node id, by default
    ``proxy_chain.node_id()``; *max_hops* defaults to ``MCP_PROXY_MAX_HOPS`` (3).
    A refused ``tools/call`` is an ``isError`` result (``loop_detected``,
    ``too_many_hops``, ``deadline_exceeded``) with the chain as ``path``. A refused
    ``tools/list`` answers with no tools: the MCP SDK also lists tools inside a
    ``tools/call`` (to validate its arguments), with the call's ``_meta``, and an error
    there would hide the call's own, clearer refusal.
    """

    def __init__(self, *, self_id: str | None = None, max_hops: int | None = None) -> None:
        self.self_id = self_id if self_id is not None else proxy_chain.node_id()
        self.max_hops = max_hops if max_hops is not None else proxy_chain.max_hops()

    def _inbound(self, context: MiddlewareContext[Any]) -> InboundChain:
        return InboundChain.from_request(
            _request_headers(), _request_meta(context), self_id=self.self_id
        )

    async def on_call_tool(
        self,
        context: MiddlewareContext[mcp.types.CallToolRequestParams],
        call_next: CallNext[mcp.types.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        chain = self._inbound(context)
        try:
            chain.check(self.max_hops)
        except ProxyLoopError as exc:
            return tool_error_result(exc.code, str(exc), path=list(exc.path))
        token = proxy_chain.set_current_chain(chain)
        try:
            return await call_next(context)
        finally:
            proxy_chain.reset_current_chain(token)

    async def on_list_tools(
        self,
        context: MiddlewareContext[mcp.types.ListToolsRequest],
        call_next: CallNext[mcp.types.ListToolsRequest, Any],
    ) -> Any:
        chain = self._inbound(context)
        try:
            chain.check(self.max_hops)
        except ProxyLoopError as exc:
            logger.info("Listing no tools for a refused request (%s): %s", exc.code, exc)
            return []
        token = proxy_chain.set_current_chain(chain)
        try:
            return await call_next(context)
        finally:
            proxy_chain.reset_current_chain(token)
