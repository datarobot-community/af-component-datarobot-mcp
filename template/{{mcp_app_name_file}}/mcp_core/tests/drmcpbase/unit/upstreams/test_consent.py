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

"""Refusal results, with URL elicitation."""

from types import SimpleNamespace
from typing import Any

from fastmcp import Client
from fastmcp import FastMCP
from mcp.types import ElicitationCapability
from mcp.types import UrlElicitationCapability

from datarobot_genai_mcp.drmcpbase.upstreams.consent import TokenRefusalMiddleware
from datarobot_genai_mcp.drmcpbase.upstreams.consent import client_supports_url_elicitation
from datarobot_genai_mcp.drmcpbase.upstreams.consent import needs_connection_result
from datarobot_genai_mcp.drmcputils.token_broker import BrokerUnavailableError
from datarobot_genai_mcp.drmcputils.token_broker import ConsentRequiredError
from datarobot_genai_mcp.drmcputils.token_broker import NotGrantedError

REFUSAL = ConsentRequiredError(
    "grant_required", "https://app.example.com/c/9/page/", provider="jira", missing_scopes=["write"]
)


class FakeSession:
    def __init__(self, elicitation: ElicitationCapability | None) -> None:
        self.client_params = SimpleNamespace(capabilities=SimpleNamespace(elicitation=elicitation))
        self.elicited: list[dict[str, Any]] = []

    async def elicit_url(self, **kwargs: Any) -> None:
        self.elicited.append(kwargs)


def context(elicitation: ElicitationCapability | None) -> Any:
    return SimpleNamespace(session=FakeSession(elicitation), request_id="req-1")


class TestNeedsConnection:
    async def test_a_client_with_url_elicitation_gets_the_link_elicited(self) -> None:
        ctx = context(ElicitationCapability(url=UrlElicitationCapability()))
        assert client_supports_url_elicitation(ctx)
        result = await needs_connection_result(REFUSAL, ctx)
        [sent] = ctx.session.elicited
        assert sent["url"] == "https://app.example.com/c/9/page/"
        assert sent["message"] == "Allow this server to use your jira account, then try again."
        assert sent["related_request_id"] == "req-1"
        assert result.structured_content == {
            "error": "needs_connection",
            "message": "Allow this server to use your jira account, then try again. "
            "https://app.example.com/c/9/page/",
            "reason": "grant_required",
            "consentUrl": "https://app.example.com/c/9/page/",
            "provider": "jira",
            "missingScopes": ["write"],
        }

    async def test_form_only_clients_get_the_link_in_the_result(self) -> None:
        ctx = context(ElicitationCapability())
        assert not client_supports_url_elicitation(ctx)
        result = await needs_connection_result(REFUSAL, ctx)
        assert ctx.session.elicited == []
        assert result.structured_content["consentUrl"] == REFUSAL.consent_url  # type: ignore[index]
        assert not client_supports_url_elicitation(None)


class TestMiddleware:
    async def call(self, exc: Exception) -> Any:
        server = FastMCP("t")
        server.add_middleware(TokenRefusalMiddleware())

        @server.tool
        async def connector() -> str:
            """Use a provider."""
            raise exc

        async with Client(server) as client:
            return await client.call_tool("connector", {}, raise_on_error=False)

    async def test_a_tool_that_lets_consent_propagate(self) -> None:
        result = await self.call(REFUSAL)
        assert result.is_error
        assert result.structured_content["error"] == "needs_connection"

    async def test_not_granted_and_unavailable(self) -> None:
        result = await self.call(NotGrantedError("executor_not_allowed", "No."))
        assert (result.structured_content["error"], result.structured_content["reason"]) == (
            "not_granted",
            "executor_not_allowed",
        )
        result = await self.call(BrokerUnavailableError("quota_exceeded", retry_after=12))
        assert result.structured_content["retryAfter"] == 12

    async def test_other_errors_pass_through(self) -> None:
        result = await self.call(ValueError("plain failure"))
        assert result.is_error
        assert result.structured_content is None
