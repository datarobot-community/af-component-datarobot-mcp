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

"""Where a server may send a request on its own initiative (SSRF defence).

A server that calls URLs it was configured with (an upstream MCP server) must not be
turned into a way to reach what only it can reach: its cloud metadata endpoint, the
cluster's internal services, ``localhost``. So an outbound URL is allowed only when

- its scheme is ``https`` (``http`` only for an allowlisted host, e.g. a local test), and
- its host, and every address the host resolves to, is public: not private, loopback,
  link-local, multicast, reserved or unspecified,

unless the host is on the allowlist (``MCP_UPSTREAM_ALLOWED_HOSTS``, comma-separated,
for an in-cluster service you mean to reach). Check twice: :func:`check_outbound_url`
when the URL is configured, and :func:`check_resolved_addresses` before connecting, since
a name can resolve differently later.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from collections.abc import Collection
from collections.abc import Mapping
from urllib.parse import urlsplit

ALLOWED_HOSTS_ENV = "MCP_UPSTREAM_ALLOWED_HOSTS"

# Names that point inside the host or its network whatever DNS says.
_INTERNAL_HOST_NAMES = frozenset({"localhost", "metadata", "metadata.google.internal"})
_INTERNAL_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".cluster.local")


class UnsafeOutboundURLError(ValueError):
    """A URL this server must not call. The message says why, without credentials."""


def allowed_hosts_from_env(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """Return the lower-cased hosts in ``MCP_UPSTREAM_ALLOWED_HOSTS``."""
    env = os.environ if environ is None else environ
    raw = env.get(ALLOWED_HOSTS_ENV) or ""
    return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())


def is_public_address(address: str) -> bool:
    """Return True for a globally routable IP address, False for anything internal."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def check_outbound_url(url: str, *, allowed_hosts: Collection[str] = ()) -> str:
    """Return *url* when this server may call it; raise :class:`UnsafeOutboundURLError`.

    Checks the scheme and the host as written. An IP literal must be public; a name must
    not be an internal one. Resolution is checked separately, before connecting.
    """
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if not host:
        raise UnsafeOutboundURLError("The URL has no host.")
    if parts.username or parts.password:
        raise UnsafeOutboundURLError("The URL must not carry credentials.")
    allowed = host in {h.lower() for h in allowed_hosts}
    if parts.scheme != "https" and not (parts.scheme == "http" and allowed):
        raise UnsafeOutboundURLError(
            f"Only https URLs are allowed, not {parts.scheme or 'none'}://."
        )
    if allowed:
        return url
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if host in _INTERNAL_HOST_NAMES or host.endswith(_INTERNAL_HOST_SUFFIXES):
            raise UnsafeOutboundURLError(f"{host} is an internal host name.") from None
        return url
    if not is_public_address(host):
        raise UnsafeOutboundURLError(f"{host} is not a public address.")
    return url


async def check_resolved_addresses(
    host: str, port: int | None = None, *, allowed_hosts: Collection[str] = ()
) -> list[str]:
    """Resolve *host* and return its addresses when every one is public.

    Raises :class:`UnsafeOutboundURLError` when any address is internal, or when the name
    doesn't resolve. An allowlisted host is returned unresolved (``[]``).
    """
    if host.lower() in {h.lower() for h in allowed_hosts}:
        return []
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeOutboundURLError(f"{host} doesn't resolve.") from exc
    addresses = sorted({str(info[4][0]) for info in infos})
    internal = [a for a in addresses if not is_public_address(a)]
    if internal or not addresses:
        raise UnsafeOutboundURLError(f"{host} resolves to an address that is not public.")
    return addresses
