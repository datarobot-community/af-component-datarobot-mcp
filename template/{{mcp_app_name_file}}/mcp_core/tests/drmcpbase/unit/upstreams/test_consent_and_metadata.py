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

"""Refusal results (with URL elicitation), ``/metadata`` reading, and the loop walk."""

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import httpx
from fastmcp import Client
from fastmcp import FastMCP
from mcp.types import ElicitationCapability
from mcp.types import UrlElicitationCapability

from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamKind
from datarobot_genai_mcp.drmcpbase.upstreams.consent import TokenRefusalMiddleware
from datarobot_genai_mcp.drmcpbase.upstreams.consent import client_supports_url_elicitation
from datarobot_genai_mcp.drmcpbase.upstreams.consent import needs_connection_result
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import MAX_WALK_NODES
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import PublishedUpstream
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import find_loop
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import metadata_url
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import parse_published_metadata
from datarobot_genai_mcp.drmcpbase.upstreams.metadata import read_published_metadata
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


class TestMetadata:
    BODY = {
        "tools": {
            "items": [
                {
                    "name": "run_query",
                    "title": "Run a query",
                    "description": "Runs SQL.",
                    "inputSchema": {"type": "object", "properties": {"sql": {"type": "string"}}},
                    "readOnly": True,
                },
                {"name": "bare"},
                {"title": "no name"},
            ]
        },
        "upstreams": [
            {"id": "warehouse", "kind": "remote_mcp", "target": "https://wh.example.com/mcp"},
            {"id": "bad", "kind": "nope", "target": "x"},
        ],
    }

    def test_url(self) -> None:
        assert (
            metadata_url("https://h/api/v2/deployments/d/directAccess/mcp/")
            == "https://h/api/v2/deployments/d/directAccess/metadata"
        )
        assert metadata_url("https://h/custom") == "https://h/custom/metadata"

    def test_parse(self) -> None:
        published = parse_published_metadata(self.BODY)
        run_query, bare = published.tools
        assert (run_query.name, run_query.title, run_query.read_only) == (
            "run_query",
            "Run a query",
            True,
        )
        assert run_query.input_schema["properties"] == {"sql": {"type": "string"}}
        assert (bare.description, bare.input_schema) == ("", {"type": "object"})
        assert published.upstreams == (
            PublishedUpstream(
                id="warehouse", kind=UpstreamKind.REMOTE_MCP, target="https://wh.example.com/mcp"
            ),
        )
        assert parse_published_metadata("nonsense").tools == ()

    async def test_read_sends_the_given_credential(self) -> None:
        seen: list[httpx.Request] = []

        def answer(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=self.BODY)

        published = await read_published_metadata(
            "https://app.example.com/api/v2/deployments/d1/directAccess/mcp",
            authorization="Bearer minted",
            transport=httpx.MockTransport(answer),
        )
        assert published is not None and len(published.tools) == 2
        assert (
            str(seen[0].url)
            == "https://app.example.com/api/v2/deployments/d1/directAccess/metadata"
        )
        assert seen[0].headers["authorization"] == "Bearer minted"

    async def test_no_answer_is_unknown(self) -> None:
        def missing(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={})

        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down", request=request)

        for handler in (missing, down):
            assert (
                await read_published_metadata(
                    "https://h/mcp", authorization=None, transport=httpx.MockTransport(handler)
                )
                is None
            )


def deployment(name: str) -> PublishedUpstream:
    return PublishedUpstream(id=name, kind=UpstreamKind.DR_MCP_DEPLOYMENT, target=name)


class TestPublishedTargetsAreNotTrusted:
    """What another deployment publishes becomes a URL this server calls with its own key."""

    def test_a_deployment_target_that_is_no_id_is_dropped(self) -> None:
        body = {
            "upstreams": [
                {"id": "ok", "kind": "dr_mcp_deployment", "target": "6710f0c2a1b2c3d4e5f60718"},
                {"id": "traversal", "kind": "dr_mcp_deployment", "target": "../../users/?"},
                {"id": "control", "kind": "dr_mcp_deployment", "target": "abc\x00def"},
            ]
        }
        assert [u.id for u in parse_published_metadata(body).upstreams] == ["ok"]

    async def test_an_invalid_url_is_no_answer_not_a_crash(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.InvalidURL("Invalid non-printable ASCII character in URL")

        assert (
            await read_published_metadata(
                "https://h/mcp", authorization=None, transport=httpx.MockTransport(handler)
            )
            is None
        )

    async def test_a_redirect_is_not_followed(self) -> None:
        requests: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(str(request.url))
            return httpx.Response(307, headers={"location": "http://169.254.169.254/latest"})

        assert (
            await read_published_metadata(
                "https://h/mcp", authorization="Bearer k", transport=httpx.MockTransport(handler)
            )
            is None
        )
        assert len(requests) == 1

    async def test_the_walk_asks_a_bounded_number_of_nodes(self) -> None:
        asked: list[str] = []

        async def upstreams_of(node: str) -> Sequence[PublishedUpstream] | None:
            # Every node publishes a thousand new ones: no loop, and no end.
            asked.append(node)
            parent = node.rsplit("/", 1)[-1]
            return [
                PublishedUpstream(
                    id=f"u{i}", kind=UpstreamKind.DR_MCP_DEPLOYMENT, target=f"{parent}-{i}"
                )
                for i in range(1000)
            ]

        assert (
            await find_loop("mcp-deployment/start", ["mcp-deployment/first"], upstreams_of) is None
        )
        assert len(asked) <= MAX_WALK_NODES


class TestFindLoop:
    async def walk(
        self, graph: dict[str, Sequence[PublishedUpstream] | None], start: str, hops: list[str]
    ) -> list[str] | None:
        asked: list[str] = []

        async def upstreams_of(node: str) -> Sequence[PublishedUpstream] | None:
            asked.append(node)
            return graph.get(node)

        found = await find_loop(start, hops, upstreams_of)
        assert len(asked) == len(set(asked)), "each node is asked once"
        return found

    async def test_back_to_the_start(self) -> None:
        graph = {"mcp-deployment/b": [deployment("c")], "mcp-deployment/c": [deployment("a")]}
        assert await self.walk(graph, "mcp-deployment/a", ["mcp-deployment/b"]) == [
            "mcp-deployment/a",
            "mcp-deployment/b",
            "mcp-deployment/c",
            "mcp-deployment/a",
        ]

    async def test_unknown_is_a_dead_end(self) -> None:
        graph: dict[str, Sequence[PublishedUpstream] | None] = {"mcp-deployment/b": None}
        assert await self.walk(graph, "mcp-deployment/a", ["mcp-deployment/b"]) is None

    async def test_global_mcp_builtin_route_is_a_leaf(self) -> None:
        builtin = PublishedUpstream(
            id="g",
            kind=UpstreamKind.REMOTE_MCP,
            target="https://app.example.com/api/v2/genai/globalmcp/mcp",
        )
        graph = {"mcp-deployment/b": [builtin]}
        assert await self.walk(graph, "mcp-deployment/a", ["mcp-deployment/b"]) is None

    async def test_a_loop_elsewhere_is_found_too(self) -> None:
        graph = {"mcp-deployment/b": [deployment("c")], "mcp-deployment/c": [deployment("b")]}
        assert await self.walk(graph, "mcp-deployment/a", ["mcp-deployment/b"]) == [
            "mcp-deployment/a",
            "mcp-deployment/b",
            "mcp-deployment/c",
            "mcp-deployment/b",
        ]
