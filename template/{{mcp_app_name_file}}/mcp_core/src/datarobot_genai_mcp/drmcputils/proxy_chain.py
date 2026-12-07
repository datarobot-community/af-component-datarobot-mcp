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

"""The chain of MCP servers a request has come through, so a proxy loop fails fast.

Every proxy relationship is an edge "X calls Y as a client". Each of our servers, before it
calls out, sends the chain it received plus its own node id:

- as the header ``x-datarobot-mcp-via: globalmcp/proxy,mcp-deployment/6710...``
- and in the request's ``_meta`` as ``com.datarobot/via`` (a list), next to
  ``com.datarobot/deadline``, an absolute RFC 3339 time after which nobody calls further.

A server receiving a request refuses it at once:

- ``loop_detected`` when its own id is already in the chain;
- ``too_many_hops`` when the chain is longer than ``MCP_PROXY_MAX_HOPS`` (default 3);
- ``deadline_exceeded`` when the deadline has passed.

A client can only add entries, which gets its own call refused: the chain is *set* by our
client, never forwarded from the inbound request as is. So spoofing it is harmless.

Node ids (the same strings Global MCP's selection graph uses):

- ``globalmcp/proxy`` and ``globalmcp/mcp``: Global MCP's two routes; ``/mcp`` is a leaf.
- ``mcp-deployment/<deploymentId>``: a DataRobot MCP deployment (``MLOPS_DEPLOYMENT_ID``).
- ``mcp-workload/<workloadId>``: an MCP server on the Workload API (``WORKLOAD_ID``).
- a remote MCP server's URL, normalised by :func:`remote_mcp_node`.
- ``stdio/<package>``: a packaged stdio server inside a user MCP, always a leaf.

``MCP_NODE_ID`` overrides the id a server gives itself.
"""

from __future__ import annotations

import contextvars
import os
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any
from typing import Literal
from urllib.parse import urlsplit

VIA_HEADER = "x-datarobot-mcp-via"
VIA_META_KEY = "com.datarobot/via"
DEADLINE_META_KEY = "com.datarobot/deadline"

MAX_HOPS_ENV = "MCP_PROXY_MAX_HOPS"
NODE_ID_ENV = "MCP_NODE_ID"
DEFAULT_MAX_HOPS = 3

PROXY_NODE = "globalmcp/proxy"
BUILTIN_NODE = "globalmcp/mcp"

# A chain longer than this is refused whatever MCP_PROXY_MAX_HOPS says, and an entry
# longer than this is cut: both only bound the work a hostile header can cause.
_MAX_PARSED_ENTRIES = 32
_MAX_ENTRY_LENGTH = 512

# How Global MCP's routes appear in a URL: through the monolith's proxy
# (/api/v2/genai/globalmcp/...), Envoy's prefix (/api-gw/genai/globalmcp/...), or the
# in-cluster service (global-mcp:8000/...).
_GLOBAL_MCP_PATH_PREFIX = "/genai/globalmcp"
_GLOBAL_MCP_SERVICE_HOST_PREFIX = "global-mcp"

ProxyRefusalCode = Literal["loop_detected", "too_many_hops", "deadline_exceeded"]


class ProxyLoopError(Exception):
    """A request refused by the chain check. ``path`` is the chain that was refused,
    with this server's id appended for ``loop_detected``.
    """

    code: ProxyRefusalCode
    path: tuple[str, ...]

    def __init__(self, code: ProxyRefusalCode, path: Sequence[str], detail: str = "") -> None:
        self.code = code
        self.path = tuple(path)
        message = (
            detail
            or {
                "loop_detected": "This request already came through this server",
                "too_many_hops": "This request has come through too many MCP servers",
                "deadline_exceeded": "This request's deadline has passed",
            }[code]
        )
        if self.path:
            message = f"{message}: {' -> '.join(self.path)}"
        super().__init__(message)


# --- Node ids ---------------------------------------------------------------------------


def deployment_node(deployment_id: str) -> str:
    return f"mcp-deployment/{deployment_id}"


def workload_node(workload_id: str) -> str:
    return f"mcp-workload/{workload_id}"


def stdio_node(package: str) -> str:
    return f"stdio/{package}"


def remote_mcp_node(url: str) -> str:
    """Name a remote MCP server by its URL: lower-case scheme and host, the port when it
    isn't implied, the path without a trailing slash. Global MCP's own routes get their
    fixed names, whatever host they are reached on.
    """
    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/")
    host = (parts.hostname or "").lower()
    on_global_mcp_service = host.startswith(_GLOBAL_MCP_SERVICE_HOST_PREFIX)
    if path.endswith(f"{_GLOBAL_MCP_PATH_PREFIX}/proxy/mcp") or (
        on_global_mcp_service and path == "/proxy/mcp"
    ):
        return PROXY_NODE
    if path.endswith(f"{_GLOBAL_MCP_PATH_PREFIX}/mcp") or (
        on_global_mcp_service and path == "/mcp"
    ):
        return BUILTIN_NODE
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    return f"{parts.scheme.lower()}://{netloc}{path}"


def node_id(environ: Mapping[str, str] | None = None) -> str | None:
    """Return this server's node id: ``MCP_NODE_ID``, else its workload or deployment id, else
    None (a server run by hand has no id, and can't be part of a loop it can name).
    """
    env = os.environ if environ is None else environ

    def read(name: str) -> str | None:
        return (env.get(name) or "").strip() or None

    if explicit := read(NODE_ID_ENV):
        return explicit
    if workload_id := read("WORKLOAD_ID"):
        return workload_node(workload_id)
    if deployment_id := read("MLOPS_DEPLOYMENT_ID"):
        return deployment_node(deployment_id)
    return None


def max_hops(environ: Mapping[str, str] | None = None) -> int:
    """``MCP_PROXY_MAX_HOPS`` as a positive integer, else 3."""
    env = os.environ if environ is None else environ
    try:
        value = int((env.get(MAX_HOPS_ENV) or "").strip())
    except ValueError:
        return DEFAULT_MAX_HOPS
    return value if value > 0 else DEFAULT_MAX_HOPS


# --- Parsing and checking ---------------------------------------------------------------


def parse_via(value: object) -> tuple[str, ...]:
    """Read a chain from the header (comma-separated) or ``_meta`` (a list of strings).

    Blank entries are dropped. At most 32 entries are read; past that the chain is longer
    than any hop limit, so it is refused anyway.
    """
    if isinstance(value, str):
        items: Iterable[Any] = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        # None, or whatever else a client put in _meta: not a chain.
        return ()
    chain: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        entry = item.strip()[:_MAX_ENTRY_LENGTH]
        if entry:
            chain.append(entry)
        if len(chain) > _MAX_PARSED_ENTRIES:
            break
    return tuple(chain)


def format_via(chain: Sequence[str]) -> str:
    return ",".join(chain)


def merge_chains(*chains: Sequence[str]) -> tuple[str, ...]:
    """Join chains read from different places (header, ``_meta``), keeping the first
    occurrence of each entry in order. A repeated entry inside one chain is kept: it is
    already a loop.
    """
    merged: list[str] = []
    seen: set[str] = set()
    for chain in chains:
        local: set[str] = set()
        for entry in chain:
            if entry in seen and entry not in local:
                continue
            merged.append(entry)
            local.add(entry)
        seen.update(local)
    return tuple(merged)


def check(chain: Sequence[str], self_id: str | None, max_hops: int = DEFAULT_MAX_HOPS) -> None:
    """Raise :class:`ProxyLoopError` when *chain* already holds *self_id*, holds any entry
    twice, or is longer than *max_hops*.
    """
    if self_id and self_id in chain:
        raise ProxyLoopError("loop_detected", [*chain, self_id])
    if len(set(chain)) != len(chain):
        raise ProxyLoopError("loop_detected", chain)
    if len(chain) > max_hops:
        raise ProxyLoopError("too_many_hops", chain)


def parse_deadline(value: Any) -> datetime | None:
    """Read ``com.datarobot/deadline`` (RFC 3339). Anything unreadable is no deadline."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def format_deadline(deadline: datetime) -> str:
    return deadline.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class InboundChain:
    """What a request brought: the chain so far, its deadline, and the id of the server
    (or route) it reached. Set per request by the server's loop guard.
    """

    via: tuple[str, ...] = ()
    deadline: datetime | None = None
    self_id: str | None = None

    @classmethod
    def from_request(
        cls,
        headers: Mapping[str, str],
        meta: Mapping[str, Any] | None,
        *,
        self_id: str | None = None,
    ) -> InboundChain:
        """Read the chain from the ``x-datarobot-mcp-via`` header and ``_meta``."""
        header = next((v for k, v in headers.items() if k.lower() == VIA_HEADER), None)
        meta = meta or {}
        return cls(
            via=merge_chains(parse_via(header), parse_via(meta.get(VIA_META_KEY))),
            deadline=parse_deadline(meta.get(DEADLINE_META_KEY)),
            self_id=self_id,
        )

    def check(self, max_hops: int = DEFAULT_MAX_HOPS, *, now: datetime | None = None) -> None:
        """Raise :class:`ProxyLoopError` for a loop, too many hops, or a passed deadline."""
        check(self.via, self.self_id, max_hops)
        if self.deadline is not None and self.deadline <= (now or datetime.now(UTC)):
            raise ProxyLoopError("deadline_exceeded", self.via)

    def outbound(self) -> tuple[str, ...]:
        """Return the chain to send on: what came in, plus this server."""
        return (*self.via, self.self_id) if self.self_id else self.via

    def outbound_deadline(
        self, timeout_s: float | None, *, now: datetime | None = None
    ) -> datetime | None:
        """Return the smaller of the inbound deadline and *now* + *timeout_s*."""
        start = now or datetime.now(UTC)
        own = start + timedelta(seconds=timeout_s) if timeout_s is not None else None
        candidates = [d for d in (self.deadline, own) if d is not None]
        return min(candidates) if candidates else None

    def remaining_s(self, timeout_s: float, *, now: datetime | None = None) -> float:
        """How long the next call may take: *timeout_s*, or less if the deadline is nearer."""
        if self.deadline is None:
            return timeout_s
        left = (self.deadline - (now or datetime.now(UTC))).total_seconds()
        return max(0.0, min(timeout_s, left))


_current_chain: contextvars.ContextVar[InboundChain | None] = contextvars.ContextVar(
    "datarobot_genai_proxy_chain", default=None
)


def current_chain() -> InboundChain:
    """Return the current request's chain; outside a request, an empty chain whose self id is
    :func:`node_id`.
    """
    return _current_chain.get() or InboundChain(self_id=node_id())


def set_current_chain(chain: InboundChain | None) -> contextvars.Token[InboundChain | None]:
    return _current_chain.set(chain)


def reset_current_chain(token: contextvars.Token[InboundChain | None]) -> None:
    _current_chain.reset(token)


def outbound_headers() -> dict[str, str]:
    """``{"x-datarobot-mcp-via": "<chain>,<this server>"}`` for an outbound call, or {}
    when there is nothing to send.
    """
    chain = current_chain().outbound()
    return {VIA_HEADER: format_via(chain)} if chain else {}


def outbound_meta(timeout_s: float | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Return the ``_meta`` entries for an outbound call: the chain and the deadline."""
    inbound = current_chain()
    meta: dict[str, Any] = {}
    if chain := inbound.outbound():
        meta[VIA_META_KEY] = list(chain)
    if deadline := inbound.outbound_deadline(timeout_s, now=now):
        meta[DEADLINE_META_KEY] = format_deadline(deadline)
    return meta
