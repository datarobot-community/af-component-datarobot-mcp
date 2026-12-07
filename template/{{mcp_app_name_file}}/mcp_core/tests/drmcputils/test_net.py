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

"""The SSRF guard for URLs a server calls on its own."""

import socket
from typing import Any

import pytest

from datarobot_genai_mcp.drmcputils import net
from datarobot_genai_mcp.drmcputils.net import UnsafeOutboundURLError
from datarobot_genai_mcp.drmcputils.net import check_outbound_url
from datarobot_genai_mcp.drmcputils.net import check_resolved_addresses
from datarobot_genai_mcp.drmcputils.net import is_public_address


@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.example.com/mcp",
        "https://93.184.216.34/mcp",
        "https://[2606:2800:220:1:248:1893:25c8:1946]/mcp",
    ],
)
def test_public_https_is_allowed(url: str) -> None:
    assert check_outbound_url(url) == url


@pytest.mark.parametrize(
    "url,reason",
    [
        ("http://mcp.example.com/mcp", "https"),
        ("ftp://mcp.example.com/mcp", "https"),
        ("https:///mcp", "no host"),
        ("https://user:pw@mcp.example.com/mcp", "credentials"),
        ("https://localhost/mcp", "internal"),
        ("https://api.svc.cluster.local/mcp", "internal"),
        ("https://metadata.google.internal/computeMetadata", "internal"),
        ("https://169.254.169.254/latest/meta-data", "not a public"),
        ("https://10.0.0.5/mcp", "not a public"),
        ("https://127.0.0.1/mcp", "not a public"),
        ("https://[::1]/mcp", "not a public"),
        ("https://[::ffff:10.0.0.5]/mcp", "not a public"),
        ("https://0.0.0.0/mcp", "not a public"),
    ],
)
def test_internal_or_plain_urls_are_refused(url: str, reason: str) -> None:
    with pytest.raises(UnsafeOutboundURLError, match=reason):
        check_outbound_url(url)


def test_allowlisted_host_may_be_internal_and_http() -> None:
    allowed = net.allowed_hosts_from_env(
        {"MCP_UPSTREAM_ALLOWED_HOSTS": " LocalHost , team-mcp.svc "}
    )
    assert allowed == frozenset({"localhost", "team-mcp.svc"})
    assert check_outbound_url("http://localhost:8080/mcp", allowed_hosts=allowed)
    assert check_outbound_url("https://team-mcp.svc/mcp", allowed_hosts=allowed)


@pytest.mark.parametrize("address", ["10.1.2.3", "fe80::1%eth0", "224.0.0.1", "not-an-ip"])
def test_internal_addresses(address: str) -> None:
    assert not is_public_address(address)


def _fake_getaddrinfo(addresses: list[str]) -> Any:
    async def getaddrinfo(host: str, port: int | None, **_: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port or 443)) for a in addresses]

    return getaddrinfo


async def test_resolution_must_be_public(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _fake_getaddrinfo(["93.184.216.34"]))
    assert await check_resolved_addresses("mcp.example.com", 443) == ["93.184.216.34"]

    monkeypatch.setattr(loop, "getaddrinfo", _fake_getaddrinfo(["93.184.216.34", "10.0.0.7"]))
    with pytest.raises(UnsafeOutboundURLError, match="not public"):
        await check_resolved_addresses("rebind.example.com", 443)

    assert await check_resolved_addresses("team-mcp.svc", allowed_hosts={"team-mcp.svc"}) == []
