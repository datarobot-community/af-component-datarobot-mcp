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

"""``UpstreamProvider``: serve the tools of declared upstream MCP servers.

A FastMCP provider, the client side of plan 2's proxying, for Global MCP's
``/proxy/mcp`` and for user MCPs. It replaces ``UserMCPProvider``.

- **Listing** reads the declared tool snapshots: no network call, no token. An upstream
  without a snapshot (``static`` or ``none`` sign-in only) is listed live once, with its
  own credential, and the list is reused for five minutes.
- **Routing**: a tool's name is ``<namespace>__<tool>``, so a call goes to exactly one
  upstream, found from the namespace.
- **Signing in** follows each upstream's ``outbound_auth``: a token minted for that
  upstream for the caller (``minted``), a team credential (``static``), or nothing.
  The caller's own credential and headers never go upstream; only trace headers
  (``traceparent``, ``tracestate``, ``baggage``, ``x-request-id``) and the proxy chain.
- **Connections**: one connection pool per HTTP upstream for the provider's lifespan;
  one kept-alive process per stdio package; at most ``max_concurrency`` calls at once.
- **Failing**: a refused mint is a ``needs_connection``, ``not_granted`` or
  ``broker_unavailable`` result, never a call with another credential; an upstream that
  can't be reached or errors is ``upstream_unavailable``. A 401 from a ``minted``
  upstream is retried once with a freshly minted token; a call the upstream completed
  is never retried.
- **Loops**: the call carries the proxy chain and a deadline, and is refused before
  calling out when the upstream is already in the chain, the chain is too long, or the
  deadline has passed.

Each served tool carries ``meta.tool_category = "PROXIED_MCP"`` and
``meta.upstream = <upstream id>``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections.abc import AsyncIterator
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import asynccontextmanager
from typing import Any

import httpx2
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.context import Context
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.providers import Provider
from fastmcp.server.providers.proxy import ProxyClient
from fastmcp.tools import Tool
from fastmcp.tools import ToolResult
from fastmcp.utilities.versions import VersionSpec
from mcp.types import ToolAnnotations

from datarobot_genai_mcp.drmcpbase.dynamic_tools.enums import DataRobotMCPToolCategory
from datarobot_genai_mcp.drmcpbase.fastmcp_transforms.utils import is_category_disabled_for_request
from datarobot_genai_mcp.drmcpbase.upstreams.consent import refusal_result
from datarobot_genai_mcp.drmcpbase.upstreams.results import tool_error_result
from datarobot_genai_mcp.drmcpbase.upstreams.spec import NAMESPACE_SEPARATOR
from datarobot_genai_mcp.drmcpbase.upstreams.spec import OutboundAuth
from datarobot_genai_mcp.drmcpbase.upstreams.spec import ToolSnapshotEntry
from datarobot_genai_mcp.drmcpbase.upstreams.spec import UpstreamConfigError
from datarobot_genai_mcp.drmcpbase.upstreams.spec import UpstreamKind
from datarobot_genai_mcp.drmcpbase.upstreams.spec import UpstreamSpec
from datarobot_genai_mcp.drmcpbase.upstreams.spec import proxy_tool_name
from datarobot_genai_mcp.drmcpbase.upstreams.spec import validate_upstreams
from datarobot_genai_mcp.drmcputils import proxy_chain
from datarobot_genai_mcp.drmcputils.net import allowed_hosts_from_env
from datarobot_genai_mcp.drmcputils.net import check_resolved_addresses
from datarobot_genai_mcp.drmcputils.token_broker import NotGrantedError
from datarobot_genai_mcp.drmcputils.token_broker import TokenBroker
from datarobot_genai_mcp.drmcputils.token_broker import TokenBrokerError
from datarobot_genai_mcp.drmcputils.token_broker import TokenTarget
from datarobot_genai_mcp.drmcputils.token_broker import current_principal

logger = logging.getLogger(__name__)

PROXIED_TOOL_CATEGORY = DataRobotMCPToolCategory.PROXIED_MCP.name

# Inbound headers that may go upstream: tracing only. Credentials and the caller's
# x-datarobot-* headers never do.
FORWARDED_HEADERS = frozenset({"traceparent", "tracestate", "baggage", "x-request-id"})

LIVE_LIST_TTL_S = 300.0
LIVE_LIST_FAILURE_TTL_S = 30.0
_RESOLUTION_TTL_S = 60.0

TransportFactory = Callable[[UpstreamSpec], httpx2.AsyncBaseTransport]
"""Builds the connection pool for one HTTP upstream (tests pass an in-process one)."""


def deployment_mcp_url(datarobot_endpoint: str, deployment_id: str) -> str:
    """Return ``<endpoint>/deployments/<id>/directAccess/mcp``, the MCP URL of a DataRobot
    MCP deployment (*datarobot_endpoint* ends in ``/api/v2``).
    """
    return f"{datarobot_endpoint.rstrip('/')}/deployments/{deployment_id}/directAccess/mcp"


class _SharedTransport(httpx2.AsyncBaseTransport):
    """A connection pool shared by short-lived clients: closing a client leaves it open.

    The provider's lifespan owns and closes the pool.
    """

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self._inner = inner
        # Whether the upstream answered 401: the MCP SDK reports any non-2xx answer to a
        # request as a generic JSON-RPC error, so the status is only visible here.
        self.saw_unauthorized = False

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await self._inner.handle_async_request(request)
        if response.status_code == 401:
            self.saw_unauthorized = True
        return response

    async def aclose(self) -> None:
        return None


class GuardedTransport(httpx2.AsyncBaseTransport):
    """Refuses a request whose host resolves to an internal address (SSRF), checked per
    host at most once a minute, before connecting. Allowlisted hosts are not checked.
    """

    def __init__(self, inner: httpx2.AsyncBaseTransport, *, allowed_hosts: frozenset[str]) -> None:
        self._inner = inner
        self._allowed_hosts = allowed_hosts
        self._checked: dict[tuple[str, int | None], float] = {}

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        key = (request.url.host, request.url.port)
        now = time.monotonic()
        if now - self._checked.get(key, -_RESOLUTION_TTL_S) >= _RESOLUTION_TTL_S:
            await check_resolved_addresses(key[0], key[1], allowed_hosts=self._allowed_hosts)
            self._checked[key] = now
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def default_transport_factory(spec: UpstreamSpec) -> httpx2.AsyncBaseTransport:
    """Return a pooled transport; for a remote upstream, guarded against internal hosts."""
    pool = httpx2.AsyncHTTPTransport(
        limits=httpx2.Limits(
            max_connections=spec.max_concurrency * 2,
            max_keepalive_connections=spec.max_concurrency,
        )
    )
    if spec.kind == UpstreamKind.REMOTE_MCP:
        return GuardedTransport(pool, allowed_hosts=allowed_hosts_from_env())
    return pool


class UpstreamPools:
    """Connection pools and concurrency limits for HTTP upstreams, one of each per
    upstream id, shared by every :class:`UpstreamProvider` given it.

    A server that builds a provider per request (Global MCP's ``/proxy/mcp`` serves each
    caller's picks) keeps one of these for the process and closes it at shutdown; the
    providers borrow it and never close it. A provider without one owns its own.
    Pools belong to the event loop that made them; on a new loop they start over.
    """

    def __init__(self, transport_factory: TransportFactory | None = None) -> None:
        self._factory = transport_factory or default_transport_factory
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pools: dict[str, httpx2.AsyncBaseTransport] = {}
        self._semaphores: dict[str, asyncio.Semaphore] = {}

    def _on_this_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop, self._pools, self._semaphores = loop, {}, {}

    def pool(self, spec: UpstreamSpec) -> httpx2.AsyncBaseTransport:
        """Return the connection pool for *spec*'s upstream, making it on first use."""
        self._on_this_loop()
        pool = self._pools.get(spec.id)
        if pool is None:
            pool = self._pools[spec.id] = self._factory(spec)
        return pool

    def semaphore(self, spec: UpstreamSpec) -> asyncio.Semaphore:
        """Return the limit on concurrent calls to *spec*'s upstream."""
        self._on_this_loop()
        return self._semaphores.setdefault(spec.id, asyncio.Semaphore(spec.max_concurrency))

    async def aclose(self) -> None:
        """Close every pool made on the running loop."""
        if self._loop is not asyncio.get_running_loop():
            self._pools, self._semaphores = {}, {}
            return
        pools, self._pools = list(self._pools.values()), {}
        await asyncio.gather(*(pool.aclose() for pool in pools), return_exceptions=True)


class UpstreamUnauthorizedError(Exception):
    """The upstream answered 401: it refused the token before doing anything."""

    def __init__(self, upstream_id: str) -> None:
        super().__init__(f"upstream {upstream_id!r} refused its token (HTTP 401)")
        self.upstream_id = upstream_id


def _http_status(exc: BaseException) -> int | None:
    """Return the HTTP status inside *exc* (or an exception group around it), if any."""
    if isinstance(exc, UpstreamUnauthorizedError):
        return 401
    if isinstance(exc, httpx2.HTTPStatusError):
        return exc.response.status_code
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            if (status := _http_status(inner)) is not None:
                return status
    cause = exc.__cause__
    return _http_status(cause) if cause is not None and cause is not exc else None


def _setting(name: str, environ: Mapping[str, str] | None) -> str:
    """Read a setting: from *environ* when given, else the runtime parameter
    ``MLOPS_RUNTIME_PARAM_<name>`` (a credential's API token included), then the
    environment variable.
    """
    if environ is not None:
        return (environ.get(name) or "").strip()
    from datarobot.core.config import getenv  # noqa: PLC0415 — the SDK, only when needed

    value = getenv(name)
    return str(value).strip() if value else ""


def _inbound_headers() -> dict[str, str]:
    try:
        return get_http_headers(include_all=True)
    except RuntimeError:
        return {}


def _snapshot_entry(tool: Any) -> ToolSnapshotEntry:
    """Turn an upstream's ``tools/list`` entry into a snapshot entry."""
    annotations = getattr(tool, "annotations", None)
    return ToolSnapshotEntry(
        name=tool.name,
        title=getattr(tool, "title", None),
        description=getattr(tool, "description", None) or "",
        read_only=getattr(annotations, "read_only_hint", None) if annotations else None,
        input_schema=getattr(tool, "input_schema", None) or {"type": "object"},
    )


def stdio_command(command: str) -> str:
    """Return the program to start: ``python`` (or ``python3``) means this server's own
    interpreter, so a package installed with the app is found.
    """
    return sys.executable if command in ("python", "python3") else command


class UpstreamTool(Tool):
    """A tool listed from an upstream's snapshot. Running it calls that one upstream."""

    _upstream_id: str = ""
    _backend_name: str = ""
    _provider: Any = None

    async def run(self, arguments: dict[str, Any], context: Context | None = None) -> ToolResult:
        provider: UpstreamProvider = self._provider
        return await provider.call_upstream(
            self._upstream_id, self._backend_name, arguments, context
        )


class UpstreamProvider(Provider):
    """Serves the tools of *upstreams*.

    *token_broker* mints for ``minted`` upstreams (required when there is one).
    *datarobot_endpoint* (``.../api/v2``, default ``DATAROBOT_ENDPOINT``) locates
    ``dr_mcp_deployment`` upstreams. *self_node* is this server's node id (default
    ``proxy_chain.node_id()``), used to refuse an upstream that is the server itself.
    *max_hops* defaults to ``MCP_PROXY_MAX_HOPS``. *pools* shares connection pools and
    concurrency limits between providers (see :class:`UpstreamPools`); without it the
    provider owns its own, built with *transport_factory*.

    A ``minted`` upstream with a ``provider`` gets a token for that provider
    (``TokenTarget.for_provider``), as the connect broker mints it; any other ``minted``
    upstream gets a token for itself (``TokenTarget.for_mcp_server``). A broker that
    mints both kinds routes by target kind (``RoutingTokenBroker``).

    Raises :class:`UpstreamConfigError` when the upstreams can't be served as configured,
    e.g. a ``static`` upstream whose credential variable is unset.
    """

    def __init__(
        self,
        upstreams: Sequence[UpstreamSpec],
        *,
        token_broker: TokenBroker | None = None,
        datarobot_endpoint: str | None = None,
        self_node: str | None = None,
        max_hops: int | None = None,
        transport_factory: TransportFactory | None = None,
        pools: UpstreamPools | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__()
        env = os.environ if environ is None else environ
        validate_upstreams(upstreams, self_node=self_node or proxy_chain.node_id(env))
        endpoint = datarobot_endpoint or _setting("DATAROBOT_ENDPOINT", environ) or None
        self._static_credentials: dict[str, str] = {}
        self._stdio_env: dict[str, dict[str, str]] = {}
        for spec in upstreams:
            if spec.outbound_auth == OutboundAuth.MINTED and token_broker is None:
                raise UpstreamConfigError(
                    f"Upstream {spec.id!r} is minted, but this server has no token broker."
                )
            if spec.kind == UpstreamKind.DR_MCP_DEPLOYMENT and not endpoint:
                raise UpstreamConfigError(
                    f"Upstream {spec.id!r} is a DataRobot deployment, but DATAROBOT_ENDPOINT "
                    "is not set."
                )
            if spec.kind == UpstreamKind.STDIO_PACKAGE:
                self._stdio_env[spec.id] = self._child_env(spec, environ)
            elif spec.outbound_auth == OutboundAuth.STATIC and spec.credential_env:
                credential = _setting(spec.credential_env, environ)
                if not credential:
                    raise UpstreamConfigError(
                        f"Upstream {spec.id!r} signs in with {spec.credential_env}, which is "
                        "not set."
                    )
                self._static_credentials[spec.id] = credential
        self._token_broker = token_broker
        self._datarobot_endpoint = endpoint
        self._max_hops = max_hops if max_hops is not None else proxy_chain.max_hops(env)
        self._owns_pools = pools is None
        self._shared = pools if pools is not None else UpstreamPools(transport_factory)
        self._specs: dict[str, UpstreamSpec] = {spec.id: spec for spec in upstreams}
        self._by_namespace: dict[str, UpstreamSpec] = {spec.namespace: spec for spec in upstreams}
        self._tools: dict[str, UpstreamTool] = {}
        for spec in upstreams:
            for entry in spec.tool_snapshot or ():
                if spec.allows_tool(entry.name):
                    tool = self._make_tool(spec, entry)
                    self._tools[tool.name] = tool
        # Live lists are plain data and outlive an event loop; pools, locks and stdio
        # sessions belong to the loop that made them (see _on_this_loop).
        self._live: dict[str, tuple[float, dict[str, UpstreamTool]]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._live_locks: dict[str, asyncio.Lock] = {}
        self._stdio_clients: dict[str, Client[Any]] = {}
        self._stdio_locks: dict[str, asyncio.Lock] = {}

    def _on_this_loop(self) -> None:
        """Start over with pools, locks and stdio sessions on a new event loop.

        A server lists its tools in one ``asyncio.run`` at startup and serves in
        another; what the first loop made can't be used, or closed, from the second.
        """
        loop = asyncio.get_running_loop()
        if self._loop is loop:
            return
        if self._loop is not None:
            logger.debug("Event loop changed; reopening upstream connections.")
        self._loop = loop
        self._live_locks, self._stdio_locks, self._stdio_clients = {}, {}, {}

    @staticmethod
    def _child_env(spec: UpstreamSpec, environ: Mapping[str, str] | None) -> dict[str, str]:
        child = dict(spec.env)
        for name, source in spec.env_from.items():
            value = _setting(source, environ)
            if not value:
                raise UpstreamConfigError(
                    f"Upstream {spec.id!r} passes {source} to {name}, but {source} is not set."
                )
            child[name] = value
        return child

    # --- What is served ------------------------------------------------------------------

    @property
    def upstreams(self) -> tuple[UpstreamSpec, ...]:
        return tuple(self._specs.values())

    def published_upstreams(self) -> list[dict[str, str]]:
        """Return ``[{"id", "kind", "target"}]`` for ``/metadata``: what this server calls."""
        return [spec.published() for spec in self._specs.values()]

    def mcp_url(self, spec: UpstreamSpec) -> str:
        """Return the URL an HTTP upstream is called at."""
        if spec.kind == UpstreamKind.DR_MCP_DEPLOYMENT:
            return deployment_mcp_url(self._datarobot_endpoint or "", spec.target)
        return spec.target

    def token_target(self, spec: UpstreamSpec) -> TokenTarget:
        """Return what a ``minted`` upstream's token is for: its ``provider`` (a token the
        connect broker mints), else the upstream itself (``aud`` = its ``audience``, else
        its MCP URL).
        """
        if spec.provider:
            return TokenTarget.for_provider(spec.provider, scopes=spec.scopes)
        url = self.mcp_url(spec)
        return TokenTarget.for_mcp_server(spec.audience or url, resource=url, scopes=spec.scopes)

    def upstream_for_tool(self, name: str) -> UpstreamSpec | None:
        """Return the one upstream a served tool name belongs to, from its namespace."""
        namespace, separator, _ = name.partition(NAMESPACE_SEPARATOR)
        return self._by_namespace.get(namespace) if separator else None

    def _make_tool(self, spec: UpstreamSpec, entry: ToolSnapshotEntry) -> UpstreamTool:
        tool = UpstreamTool(
            name=proxy_tool_name(spec.namespace, entry.name),
            title=entry.title,
            description=entry.description,
            parameters=entry.input_schema,
            annotations=ToolAnnotations(read_only_hint=entry.read_only)
            if entry.read_only is not None
            else None,
            meta={"tool_category": PROXIED_TOOL_CATEGORY, "upstream": spec.id},
        )
        tool._upstream_id = spec.id
        tool._backend_name = entry.name
        tool._provider = self
        return tool

    async def _list_tools(self) -> Sequence[Tool]:
        if is_category_disabled_for_request(PROXIED_TOOL_CATEGORY):
            return []
        tools: list[Tool] = list(self._tools.values())
        live_specs = [spec for spec in self._specs.values() if spec.tool_snapshot is None]
        for live in await asyncio.gather(*(self._live_tools(spec) for spec in live_specs)):
            tools.extend(live.values())
        return tools

    async def _get_tool(self, name: str, version: VersionSpec | None = None) -> Tool | None:
        spec = self.upstream_for_tool(name)
        if spec is None or is_category_disabled_for_request(PROXIED_TOOL_CATEGORY):
            return None
        if spec.tool_snapshot is not None:
            return self._tools.get(name)
        return (await self._live_tools(spec)).get(name)

    async def _live_tools(self, spec: UpstreamSpec) -> dict[str, UpstreamTool]:
        """List an upstream without a snapshot, reusing the list for a while."""
        cached = self._live.get(spec.id)
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1]
        self._on_this_loop()
        lock = self._live_locks.setdefault(spec.id, asyncio.Lock())
        async with lock:
            cached = self._live.get(spec.id)
            if cached is not None and time.monotonic() < cached[0]:
                return cached[1]
            try:
                listed = await asyncio.wait_for(self._list_upstream(spec), spec.timeouts.list_s)
            except Exception as exc:  # noqa: BLE001 — an upstream that can't list serves nothing
                logger.warning(
                    "Upstream %r could not be listed (%s); its tools are not served for now.",
                    spec.id,
                    type(exc).__name__,
                )
                self._live[spec.id] = (time.monotonic() + LIVE_LIST_FAILURE_TTL_S, {})
                return {}
            tools = {}
            for entry in listed:
                if spec.allows_tool(entry.name):
                    tool = self._make_tool(spec, entry)
                    tools[tool.name] = tool
            self._live[spec.id] = (time.monotonic() + LIVE_LIST_TTL_S, tools)
            return tools

    async def _list_upstream(self, spec: UpstreamSpec) -> list[ToolSnapshotEntry]:
        if spec.kind == UpstreamKind.STDIO_PACKAGE:
            client = await self._stdio_client(spec)
            return [_snapshot_entry(tool) for tool in await client.list_tools()]
        authorization = await self._authorization(spec)
        async with self._http_client(spec, authorization, spec.timeouts.list_s) as client:
            return [_snapshot_entry(tool) for tool in await client.list_tools()]

    # --- Calling ---------------------------------------------------------------------------

    async def call_upstream(
        self,
        upstream_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        context: Context | None = None,
    ) -> ToolResult:
        """Call *tool_name* on the upstream *upstream_id* for the current request."""
        spec = self._specs.get(upstream_id)
        if spec is None:
            return tool_error_result(
                "upstream_unavailable", "No such upstream.", upstream=upstream_id
            )
        chain = proxy_chain.current_chain()
        timeout = chain.remaining_s(spec.timeouts.call_s)
        refused = self._refusal_before_calling(spec, chain, timeout)
        if refused is not None:
            return refused
        self._on_this_loop()
        try:
            async with self._semaphore(spec):
                return await self._call_with_retry(spec, tool_name, arguments, timeout)
        except TokenBrokerError as exc:
            return await refusal_result(exc, context)
        except Exception as exc:  # noqa: BLE001 — the boundary to another server
            status = _http_status(exc)
            logger.warning(
                "Upstream %r failed (%s%s).",
                spec.id,
                type(exc).__name__,
                f", HTTP {status}" if status else "",
            )
            return tool_error_result(
                "upstream_unavailable",
                f"{spec.id} could not complete the call"
                + (f" (HTTP {status})." if status else f" ({type(exc).__name__})."),
                upstream=spec.id,
            )

    def _refusal_before_calling(
        self, spec: UpstreamSpec, chain: proxy_chain.InboundChain, timeout: float
    ) -> ToolResult | None:
        """Refuse without calling out: the upstream is already on the path, the path is too
        long, or the deadline has passed.
        """
        outbound = chain.outbound()
        if spec.node in outbound:
            path = [*outbound, spec.node]
            return tool_error_result(
                "loop_detected",
                f"Calling {spec.id} would come back to a server already on this request's "
                f"path: {' -> '.join(path)}",
                path=path,
            )
        if len(outbound) > self._max_hops:
            return tool_error_result(
                "too_many_hops",
                f"This request has come through too many MCP servers: {' -> '.join(outbound)}",
                path=list(outbound),
            )
        if timeout <= 0:
            return tool_error_result(
                "deadline_exceeded", "This request's deadline has passed.", path=list(chain.via)
            )
        return None

    def _semaphore(self, spec: UpstreamSpec) -> asyncio.Semaphore:
        return self._shared.semaphore(spec)

    async def _call_with_retry(
        self, spec: UpstreamSpec, tool_name: str, arguments: dict[str, Any], timeout: float
    ) -> ToolResult:
        if spec.kind == UpstreamKind.STDIO_PACKAGE:
            return await self._call_stdio(spec, tool_name, arguments, timeout)
        for attempt in (0, 1):
            authorization = await self._authorization(spec, refresh=attempt == 1)
            try:
                return await self._call_http(spec, tool_name, arguments, authorization, timeout)
            except Exception as exc:
                # A 401 means the upstream refused the token before doing anything, so one
                # retry with a freshly minted token is safe. Nothing else is retried.
                if (
                    attempt == 0
                    and spec.outbound_auth == OutboundAuth.MINTED
                    and _http_status(exc) == 401
                ):
                    logger.info("Upstream %r refused its token; minting a new one once.", spec.id)
                    continue
                raise
        raise AssertionError("unreachable")  # pragma: no cover

    async def _authorization(self, spec: UpstreamSpec, *, refresh: bool = False) -> str | None:
        """Return the ``Authorization`` value for one call to *spec*, or None."""
        match spec.outbound_auth:
            case OutboundAuth.STATIC:
                return f"Bearer {self._static_credentials[spec.id]}"
            case OutboundAuth.MINTED:
                principal = current_principal()
                if principal is None:
                    raise NotGrantedError(
                        "no_principal", "The request doesn't name a user to act for."
                    )
                broker = self._token_broker
                assert broker is not None  # checked at construction
                target = self.token_target(spec)
                invalidate = getattr(broker, "invalidate", None)
                if refresh and callable(invalidate):
                    invalidate(principal, target)
                minted = await broker.get_token(principal, target)
                return minted.authorization_header
            case _:
                return None

    def _outbound_headers(self, authorization: str | None) -> dict[str, str]:
        headers = {k: v for k, v in _inbound_headers().items() if k.lower() in FORWARDED_HEADERS}
        headers.update(proxy_chain.outbound_headers())
        if authorization:
            headers["Authorization"] = authorization
        return headers

    def _pool(self, spec: UpstreamSpec) -> httpx2.AsyncBaseTransport:
        return self._shared.pool(spec)

    @asynccontextmanager
    async def _http_client(
        self,
        spec: UpstreamSpec,
        authorization: str | None,
        timeout: float,
        shared: _SharedTransport | None = None,
    ) -> AsyncIterator[Client[Any]]:
        """Open an MCP client session to an HTTP upstream on its shared pool.

        It never forwards the inbound request's headers; elicitation, sampling, progress
        and log messages from the upstream are relayed to the caller.
        """
        shared = shared or _SharedTransport(self._pool(spec))
        http_timeout = httpx2.Timeout(timeout, connect=spec.timeouts.connect_s)

        def client_factory(
            headers: dict[str, str] | None = None,
            timeout: httpx2.Timeout | None = None,
            auth: httpx2.Auth | None = None,
            **_: Any,
        ) -> httpx2.AsyncClient:
            return httpx2.AsyncClient(
                transport=shared,
                headers=headers,
                auth=auth,
                timeout=http_timeout,
                follow_redirects=True,
            )

        transport = StreamableHttpTransport(
            self.mcp_url(spec),
            headers=self._outbound_headers(authorization),
            httpx_client_factory=client_factory,
        )
        # ProxyClient forwards the caller's inbound headers by default (their DataRobot key
        # among them); an upstream gets only the headers built for it above.
        client: Client[Any] = ProxyClient(transport, forward_incoming_headers=False)
        async with client:
            yield client

    async def _call_http(
        self,
        spec: UpstreamSpec,
        tool_name: str,
        arguments: dict[str, Any],
        authorization: str | None,
        timeout: float,
    ) -> ToolResult:
        shared = _SharedTransport(self._pool(spec))
        try:
            async with self._http_client(spec, authorization, timeout, shared) as client:
                result = await client.call_tool_mcp(
                    tool_name,
                    arguments,
                    meta=proxy_chain.outbound_meta(timeout) or None,
                    timeout=timeout,
                )
        except Exception as exc:
            if shared.saw_unauthorized:
                raise UpstreamUnauthorizedError(spec.id) from exc
            raise
        return ToolResult(
            content=result.content,
            structured_content=result.structured_content,
            meta=result.meta,
            is_error=result.is_error,
        )

    async def _stdio_client(self, spec: UpstreamSpec) -> Client[Any]:
        """Return the kept-alive client of a stdio package, starting its process once."""
        client = self._stdio_clients.get(spec.id)
        if client is not None and client.is_connected():
            return client
        lock = self._stdio_locks.setdefault(spec.id, asyncio.Lock())
        async with lock:
            client = self._stdio_clients.get(spec.id)
            if client is not None and client.is_connected():
                return client
            transport = StdioTransport(
                command=stdio_command(spec.command[0]),
                args=list(spec.command[1:]),
                env=self._stdio_env[spec.id],
                keep_alive=True,
            )
            client = Client(transport, timeout=spec.timeouts.call_s)
            await client.__aenter__()
            self._stdio_clients[spec.id] = client
            return client

    async def _call_stdio(
        self, spec: UpstreamSpec, tool_name: str, arguments: dict[str, Any], timeout: float
    ) -> ToolResult:
        client = await self._stdio_client(spec)
        result = await client.call_tool_mcp(
            tool_name, arguments, meta=proxy_chain.outbound_meta(timeout) or None, timeout=timeout
        )
        return ToolResult(
            content=result.content,
            structured_content=result.structured_content,
            meta=result.meta,
            is_error=result.is_error,
        )

    # --- Lifespan --------------------------------------------------------------------------

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        """Stop every stdio package, and close the connection pools this provider owns."""
        if self._owns_pools:
            await self._shared.aclose()
        if self._loop is not asyncio.get_running_loop():
            # Made on another loop, which is gone: nothing here can close them.
            self._stdio_clients = {}
            return
        clients, self._stdio_clients = list(self._stdio_clients.values()), {}
        for client in clients:
            try:
                await client.__aexit__(None, None, None)
                await client.close()
            except Exception as exc:  # noqa: BLE001 — shutting down
                logger.debug("Closing a stdio upstream failed: %s", type(exc).__name__)
