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

"""What another MCP server publishes about itself, and the walk that finds a loop.

Every DataRobot MCP server publishes, at ``/metadata`` next to its ``/mcp``:

- its tools, with what a proxy needs to list them from a snapshot (``name``, ``title``,
  ``description``, ``inputSchema``, ``readOnly``);
- ``upstreams``: the MCP servers it calls, as ``{"id", "kind", "target"}``.

:func:`read_published_metadata` reads that, with a credential the caller chooses (a
token minted for that server, or this server's own). :func:`find_loop` walks the
published upstreams from a starting server and returns the first path that comes back,
so a loop is refused before it forms (no-loops layer 1). What it can't see -- a server
that changes later, a remote MCP's insides -- the request-time chain catches.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from datarobot_genai_mcp.drmcpbase.upstreams.spec import ToolSnapshotEntry
from datarobot_genai_mcp.drmcpbase.upstreams.spec import UpstreamKind
from datarobot_genai_mcp.drmcpbase.upstreams.spec import is_deployment_id
from datarobot_genai_mcp.drmcputils import proxy_chain

logger = logging.getLogger(__name__)

# Deep enough for any loop a request could make: the request-time guard refuses beyond
# MCP_PROXY_MAX_HOPS (3 by default) anyway.
MAX_WALK_DEPTH = 8
MAX_WALK_NODES = 64


@dataclass(frozen=True)
class PublishedUpstream:
    """One upstream a server says it calls."""

    id: str
    kind: UpstreamKind
    target: str

    @property
    def node(self) -> str:
        """Return its node id in the proxy graph."""
        match self.kind:
            case UpstreamKind.DR_MCP_DEPLOYMENT:
                return proxy_chain.deployment_node(self.target)
            case UpstreamKind.REMOTE_MCP:
                return proxy_chain.remote_mcp_node(self.target)
            case UpstreamKind.STDIO_PACKAGE:
                return proxy_chain.stdio_node(self.target)


@dataclass(frozen=True)
class PublishedMetadata:
    """A server's tools, as snapshot entries, and the upstreams it calls."""

    tools: tuple[ToolSnapshotEntry, ...]
    upstreams: tuple[PublishedUpstream, ...]


def metadata_url(mcp_url: str) -> str:
    """Return the ``/metadata`` URL next to an MCP URL (``.../mcp`` -> ``.../metadata``)."""
    base = mcp_url.rstrip("/")
    if base.endswith("/mcp"):
        base = base[: -len("/mcp")]
    return f"{base}/metadata"


def parse_published_metadata(body: Any) -> PublishedMetadata:
    """Read a ``/metadata`` body; entries that don't parse are skipped."""
    tools: list[ToolSnapshotEntry] = []
    upstreams: list[PublishedUpstream] = []
    if not isinstance(body, dict):
        return PublishedMetadata((), ())
    items = (body.get("tools") or {}).get("items") if isinstance(body.get("tools"), dict) else None
    for item in items or ():
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        try:
            tools.append(
                ToolSnapshotEntry(
                    name=item["name"],
                    title=item.get("title") if isinstance(item.get("title"), str) else None,
                    description=item.get("description") or "",
                    read_only=item.get("readOnly")
                    if isinstance(item.get("readOnly"), bool)
                    else None,
                    input_schema=item.get("inputSchema")
                    if isinstance(item.get("inputSchema"), dict)
                    else {"type": "object"},
                )
            )
        except ValueError:
            continue
    for item in body.get("upstreams") or ():
        if not isinstance(item, dict):
            continue
        try:
            published = PublishedUpstream(
                id=str(item["id"]), kind=UpstreamKind(item["kind"]), target=str(item["target"])
            )
        except (KeyError, ValueError):
            continue
        # The walk builds a DataRobot URL from a deployment target and sends this server's
        # key to it, so anything that isn't a deployment id is dropped.
        if published.kind == UpstreamKind.DR_MCP_DEPLOYMENT and not is_deployment_id(
            published.target
        ):
            continue
        upstreams.append(published)
    return PublishedMetadata(tuple(tools), tuple(upstreams))


async def read_published_metadata(
    mcp_url: str,
    *,
    authorization: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 10.0,
) -> PublishedMetadata | None:
    """Read the ``/metadata`` of the MCP server at *mcp_url*, or None when it doesn't
    answer with one. *authorization* is the whole ``Authorization`` value to send.
    """
    headers = {"Accept": "application/json"}
    if authorization:
        headers["Authorization"] = authorization
    try:
        async with httpx.AsyncClient(
            transport=transport, timeout=httpx.Timeout(timeout_s), follow_redirects=False
        ) as client:
            response = await client.get(metadata_url(mcp_url), headers=headers)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        logger.info("No metadata from %s (%s).", mcp_url, type(exc).__name__)
        return None
    if response.status_code != httpx.codes.OK:
        logger.info("No metadata from %s (HTTP %s).", mcp_url, response.status_code)
        return None
    try:
        return parse_published_metadata(response.json())
    except ValueError:
        return None


UpstreamsOf = Callable[[str], Awaitable[Sequence[PublishedUpstream] | None]]
"""Return what a node publishes, or None when that isn't known (a dead end, not a loop)."""


async def find_loop(
    start: str, first_hops: Sequence[str], upstreams_of: UpstreamsOf
) -> list[str] | None:
    """Return the first path from *start* through *first_hops* that comes back, or None.

    The path starts at *start* and ends at the first node visited twice, e.g.
    ``["mcp-deployment/a", "mcp-deployment/b", "mcp-deployment/a"]``. Depth-first, at
    most ``MAX_WALK_DEPTH`` deep; each node is asked once, and at most ``MAX_WALK_NODES`` are.
    """
    asked: dict[str, Sequence[PublishedUpstream] | None] = {}

    async def published(node: str) -> Sequence[PublishedUpstream]:
        if node not in asked:
            if len(asked) >= MAX_WALK_NODES:
                return ()  # a dead end: startup must not wait on an endless list
            asked[node] = await upstreams_of(node)
        return asked[node] or ()

    async def walk(path: list[str]) -> list[str] | None:
        node = path[-1]
        if node in path[:-1]:
            return path
        if len(path) > MAX_WALK_DEPTH or node == proxy_chain.BUILTIN_NODE:
            return None
        for upstream in await published(node):
            found = await walk([*path, upstream.node])
            if found is not None:
                return found
        return None

    for hop in first_hops:
        found = await walk([start, hop])
        if found is not None:
            return found
    return None
