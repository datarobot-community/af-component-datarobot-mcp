# Copyright 2026 DataRobot, Inc. and its affiliates.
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

"""The upstream HTTP layer (httpx2): SSRF guard, pooled transports, status detection."""

import socket
from typing import Any
from unittest.mock import patch

import httpx2
import pytest

from datarobot_genai_mcp.drmcpbase.upstreams.provider import GuardedTransport
from datarobot_genai_mcp.drmcpbase.upstreams.provider import UpstreamUnauthorizedError
from datarobot_genai_mcp.drmcpbase.upstreams.provider import _http_status
from datarobot_genai_mcp.drmcpbase.upstreams.provider import _SharedTransport
from datarobot_genai_mcp.drmcpbase.upstreams.provider import default_transport_factory
from datarobot_genai_mcp.drmcpbase.upstreams.spec import UpstreamSpec
from datarobot_genai_mcp.drmcputils.net import UnsafeOutboundURLError


def _resolving_to(address: str) -> Any:
    async def getaddrinfo(_loop: Any, host: str, port: Any, **_: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 443))]

    return getaddrinfo


class _Counting(httpx2.AsyncBaseTransport):
    def __init__(self, status: int = 200) -> None:
        self.calls = 0
        self.status = status

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.calls += 1
        return httpx2.Response(self.status, request=request)


def _request(url: str = "https://upstream.example.com/mcp") -> httpx2.Request:
    return httpx2.Request("POST", url)


class TestGuardedTransport:
    async def test_a_host_resolving_to_an_internal_address_is_refused_before_connecting(
        self,
    ) -> None:
        inner = _Counting()
        guard = GuardedTransport(inner, allowed_hosts=frozenset())
        loop_patch = patch("asyncio.BaseEventLoop.getaddrinfo", new=_resolving_to("10.0.0.5"))
        with loop_patch, pytest.raises(UnsafeOutboundURLError):
            await guard.handle_async_request(_request())
        assert inner.calls == 0

    async def test_a_public_host_goes_through_and_is_checked_once_per_ttl(self) -> None:
        inner = _Counting()
        guard = GuardedTransport(inner, allowed_hosts=frozenset())
        with patch(
            "datarobot_genai_mcp.drmcpbase.upstreams.provider.check_resolved_addresses"
        ) as check:
            check.return_value = ["93.184.216.34"]
            await guard.handle_async_request(_request())
            await guard.handle_async_request(_request())
        assert inner.calls == 2
        assert check.await_count == 1

    async def test_an_allowlisted_host_is_not_resolved(self) -> None:
        inner = _Counting()
        guard = GuardedTransport(inner, allowed_hosts=frozenset({"upstream.example.com"}))
        loop_patch = patch("asyncio.BaseEventLoop.getaddrinfo", new=_resolving_to("10.0.0.5"))
        with loop_patch:
            response = await guard.handle_async_request(_request())
        assert response.status_code == 200


def _spec(kind: str, target: str) -> UpstreamSpec:
    data: dict[str, Any] = {"id": "up", "kind": kind, "target": target, "namespace": "up"}
    data["outbound_auth"] = "none"
    if kind == "stdio_package":
        data["command"] = ["python", "-m", "pkg"]
    return UpstreamSpec.model_validate(data)


class TestDefaultTransportFactory:
    def test_a_remote_upstream_gets_the_ssrf_guard(self) -> None:
        transport = default_transport_factory(_spec("remote_mcp", "https://docs.example.com/mcp"))
        assert isinstance(transport, GuardedTransport)

    def test_a_datarobot_deployment_is_not_guarded(self) -> None:
        transport = default_transport_factory(
            _spec("dr_mcp_deployment", "6513f86cd799439011abcdef")
        )
        assert isinstance(transport, httpx2.AsyncHTTPTransport)


class TestSharedTransport:
    async def test_it_records_a_401(self) -> None:
        shared = _SharedTransport(_Counting(status=401))
        await shared.handle_async_request(_request())
        assert shared.saw_unauthorized

    async def test_other_statuses_are_not_a_401(self) -> None:
        shared = _SharedTransport(_Counting(status=500))
        await shared.handle_async_request(_request())
        assert not shared.saw_unauthorized


class TestHttpStatus:
    def test_reads_an_httpx2_status_error(self) -> None:
        request = _request()
        error = httpx2.HTTPStatusError(
            "x", request=request, response=httpx2.Response(403, request=request)
        )
        assert _http_status(error) == 403

    def test_a_recorded_401_is_401(self) -> None:
        assert _http_status(UpstreamUnauthorizedError("up")) == 401

    def test_looks_inside_exception_groups_and_causes(self) -> None:
        inner = UpstreamUnauthorizedError("up")
        assert _http_status(ExceptionGroup("g", [ValueError("x"), inner])) == 401
        wrapped = RuntimeError("outer")
        wrapped.__cause__ = inner
        assert _http_status(wrapped) == 401

    def test_no_status_is_none(self) -> None:
        assert _http_status(ValueError("plain")) is None
