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
"""What a project can add to the server from its own files, without editing this code.

``docs/datarobot-mcp/extending_the_server.md`` promises each of these. A project that
relies on one keeps working across template updates only while its test here passes.
"""

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest
from fastmcp import Client
from fastmcp.server.middleware import Middleware as MCPMiddleware
from fastmcp.server.middleware import MiddlewareContext
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.responses import Response
from starlette.testclient import TestClient
from starlette.types import ASGIApp
from starlette.types import Message
from starlette.types import Receive
from starlette.types import Scope
from starlette.types import Send

from datarobot_genai_mcp import drmcp
from datarobot_genai_mcp.drmcp.core import config as config_module
from datarobot_genai_mcp.drmcp.core import mcp_instance
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import DataRobotMCPServer
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import create_mcp_server
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import get_http_app_options
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import get_ordered_list_of_starlette_middlewares
from datarobot_genai_mcp.drmcp.core.mcp_instance import DataRobotMCP
from datarobot_genai_mcp.drmcp.core.mcp_instance import dr_mcp_route
from datarobot_genai_mcp.drmcp.core.middleware import OAuthJWTTokenHandlerMiddleware
from datarobot_genai_mcp.drmcputils.routes import TrailingSlashNormalizer

URL_PREFIX = "/custom/prefix"


class StampAndRecord:
    """A project's HTTP middleware: notes each path it is given and marks the response."""

    seen: list[str] = []

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        self.seen.append(scope["path"])

        async def stamp(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message["headers"], (b"x-project", b"1")]
            await send(message)

        await self._app(scope, receive, stamp)


class RecordToolCalls(MCPMiddleware):
    """A project's MCP middleware: notes the name of each tool that is called."""

    def __init__(self) -> None:
        self.called: list[str] = []

    async def on_call_tool(self, context: MiddlewareContext[Any], call_next: Any) -> Any:
        self.called.append(context.message.name)
        return await call_next(context)


@pytest.fixture
def url_prefix(monkeypatch: pytest.MonkeyPatch) -> str:
    # The config is cached module-wide; drop it so URL_PREFIX is read, and let
    # monkeypatch put the cached one back afterwards.
    monkeypatch.setenv("URL_PREFIX", URL_PREFIX + "/")
    monkeypatch.setattr(config_module, "_config", None)
    return URL_PREFIX


@pytest.fixture
def no_url_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("URL_PREFIX", raising=False)
    monkeypatch.delenv("MLOPS_RUNTIME_PARAM_URL_PREFIX", raising=False)
    monkeypatch.setattr(config_module, "_config", None)


@pytest.fixture
def server_mcp() -> Iterator[DataRobotMCP]:
    """Put a fresh server object in place of the shared one the decorators register on."""
    fresh = DataRobotMCP(name="extension-test")
    with patch.object(mcp_instance, "mcp", fresh):
        yield fresh


@pytest.fixture
def seen_paths() -> Iterator[list[str]]:
    StampAndRecord.seen = []
    yield StampAndRecord.seen
    StampAndRecord.seen = []


class TestPublicNames:
    @pytest.mark.parametrize(
        "name",
        [
            "dr_mcp_route",
            "dr_mcp_prompt",
            "dr_mcp_resource",
            "PromptInitArguments",
            "ResourceInitArguments",
        ],
    )
    def test_a_project_imports_it_from_the_package_root(self, name: str) -> None:
        # A project that has to reach into drmcp.core for a name breaks when that
        # module is reorganized; the package root is the part that stays put.
        assert name in drmcp.__all__
        assert getattr(drmcp, name) is getattr(mcp_instance, name)


class TestHttpMiddleware:
    def test_it_runs_once_the_path_is_settled_and_before_authentication(self) -> None:
        # GIVEN a project's middleware
        project = Middleware(StampAndRecord)

        # WHEN the server lists the middleware it serves with
        classes = [m.cls for m in get_ordered_list_of_starlette_middlewares([project])]

        # THEN the project's sits right after the two that settle the path (so it sees
        # one spelling) and before the ones that authenticate (so it can answer a
        # browser's preflight or refuse a caller first)
        position = classes.index(StampAndRecord)
        assert classes[position - 1] is TrailingSlashNormalizer
        assert classes[position + 1] is OAuthJWTTokenHandlerMiddleware

    def test_it_sees_each_request_with_the_url_prefix_in_place(
        self, url_prefix: str, seen_paths: list[str]
    ) -> None:
        # GIVEN the served app with a project's middleware, under URL_PREFIX
        mcp = DataRobotMCP(name="extension-test")
        DataRobotMCPServer(mcp, transport="streamable-http")
        options = get_http_app_options([Middleware(StampAndRecord)])
        client = TestClient(mcp.http_app(**options), follow_redirects=False)

        # WHEN a request arrives the way a workload gets it: without the prefix
        response = client.get("/metadata/")

        # THEN the project's middleware ran, on the settled path
        assert response.status_code == 200
        assert response.headers["x-project"] == "1"
        assert seen_paths == [f"{url_prefix}/metadata"]

    @pytest.mark.usefixtures("no_url_prefix")
    def test_the_servers_token_checks_still_refuse_a_caller_it_let_through(
        self, monkeypatch: pytest.MonkeyPatch, seen_paths: list[str]
    ) -> None:
        # GIVEN token checks switched on, and a project's middleware
        monkeypatch.setenv("MCP_ENABLE_OAUTH_CLAIM_VALIDATION", "true")
        monkeypatch.setattr(config_module, "_config", None)
        mcp = DataRobotMCP(name="extension-test")
        DataRobotMCPServer(mcp, transport="streamable-http")
        options = get_http_app_options([Middleware(StampAndRecord)])
        client = TestClient(mcp.http_app(**options), follow_redirects=False)

        # WHEN a caller with no token asks for a protected route
        response = client.get("/metadata")

        # THEN the project's middleware saw the request first, and the caller is refused
        assert seen_paths == ["/metadata"]
        assert response.status_code == 401
        assert response.headers["x-project"] == "1"

    @pytest.mark.usefixtures("no_url_prefix")
    def test_run_serves_with_it_and_with_the_callers_uvicorn_settings(self) -> None:
        # GIVEN a server created with a project's middleware
        mcp = DataRobotMCP(name="extension-test")
        project = Middleware(StampAndRecord)
        server = DataRobotMCPServer(
            mcp,
            transport="streamable-http",
            http_middleware=[project],
            enable_dynamic_tools=False,
            enable_dynamic_prompts=False,
            enable_lineage_sync=False,
        )

        # WHEN it runs with uvicorn settings of the caller's
        with patch.object(DataRobotMCP, "run_http_async", AsyncMock()) as serve:
            server.run(uvicorn_config={"timeout_keep_alive": 75})

        # THEN the app is served with both, and with the server's own options intact
        served = serve.await_args.kwargs
        assert project in served["middleware"]
        assert served["uvicorn_config"] == {"timeout_keep_alive": 75}
        assert served["stateless_http"] is True
        assert served["path"] == "/mcp"

    @pytest.mark.usefixtures("no_url_prefix")
    @pytest.mark.parametrize(
        ("key", "setting"),
        [
            ("host", "MCP_SERVER_HOST"),
            ("port", "MCP_SERVER_PORT"),
            ("log_level", "MCP_SERVER_LOG_LEVEL"),
        ],
    )
    def test_run_refuses_a_uvicorn_setting_that_the_servers_own_settings_decide(
        self, key: str, setting: str
    ) -> None:
        # GIVEN a server, and uvicorn settings that name the host, the port or the log level
        mcp = DataRobotMCP(name="extension-test")
        server = DataRobotMCPServer(mcp, transport="streamable-http")

        # WHEN it runs, THEN it stops before serving and names the setting to use instead
        with patch.object(DataRobotMCP, "run_http_async", AsyncMock()) as serve:
            with pytest.raises(ValueError, match=setting):
                server.run(uvicorn_config={key: "anything"})

        serve.assert_not_called()

    def test_create_mcp_server_takes_it(self, server_mcp: DataRobotMCP) -> None:
        project = Middleware(StampAndRecord)

        with (
            patch("datarobot_genai_mcp.drmcp.core.dr_mcp_server.mcp", server_mcp),
            patch.object(DataRobotMCP, "run_http_async", AsyncMock()) as serve,
        ):
            create_mcp_server(
                http_middleware=[project],
                enable_dynamic_tools=False,
                enable_dynamic_prompts=False,
                enable_lineage_sync=False,
            ).run()

        assert project in serve.await_args.kwargs["middleware"]


class TestRoutes:
    @staticmethod
    def _client(mcp: DataRobotMCP) -> TestClient:
        DataRobotMCPServer(mcp, transport="streamable-http")
        return TestClient(mcp.http_app(**get_http_app_options()), follow_redirects=False)

    @staticmethod
    def _add_status_route() -> None:
        @dr_mcp_route("/billing/status", methods=["GET"])
        async def billing_status(request: Request) -> Response:
            return JSONResponse({"billing": "ok"})

    def test_a_route_is_served_under_the_url_prefix(
        self, url_prefix: str, server_mcp: DataRobotMCP
    ) -> None:
        # GIVEN a project's route, written without the prefix
        self._add_status_route()
        client = self._client(server_mcp)

        # WHEN it is asked for with the prefix (a custom model) and without it (a workload)
        with_prefix = client.get(f"{url_prefix}/billing/status")
        without_prefix = client.get("/billing/status")

        # THEN both reach it
        assert with_prefix.status_code == 200
        assert with_prefix.json() == {"billing": "ok"}
        assert without_prefix.status_code == 200

    @pytest.mark.usefixtures("no_url_prefix")
    def test_a_route_is_served_at_the_root_without_a_prefix(self, server_mcp: DataRobotMCP) -> None:
        self._add_status_route()

        response = self._client(server_mcp).get("/billing/status")

        assert response.status_code == 200
        assert response.json() == {"billing": "ok"}

    @pytest.mark.usefixtures("no_url_prefix")
    def test_a_route_is_behind_the_servers_token_checks(
        self, monkeypatch: pytest.MonkeyPatch, server_mcp: DataRobotMCP
    ) -> None:
        # GIVEN token checks switched on, and a project's route
        monkeypatch.setenv("MCP_ENABLE_OAUTH_CLAIM_VALIDATION", "true")
        monkeypatch.setattr(config_module, "_config", None)
        self._add_status_route()

        # WHEN a caller with no token asks for it, THEN the caller is refused
        assert self._client(server_mcp).get("/billing/status").status_code == 401

    @pytest.mark.usefixtures("no_url_prefix")
    @pytest.mark.parametrize("path", ["/", "/metadata", "/metadata/"])
    def test_a_route_on_a_path_the_server_serves_stops_the_start(
        self, path: str, server_mcp: DataRobotMCP
    ) -> None:
        # GIVEN a project's route on a path the server serves itself. It is registered
        # first, so it would answer in the server's place: a health check or a tool
        # listing replaced without a word.
        @dr_mcp_route(path, methods=["GET"])
        async def takes_the_servers_place(request: Request) -> Response:
            return JSONResponse({})

        # WHEN the server is built, THEN it stops and names the route
        with pytest.raises(ValueError, match="takes_the_servers_place") as refusal:
            DataRobotMCPServer(server_mcp, transport="streamable-http")

        assert "the server's own" in str(refusal.value)

    @pytest.mark.usefixtures("no_url_prefix")
    def test_two_project_routes_on_one_path_and_method_stop_the_start(
        self, server_mcp: DataRobotMCP
    ) -> None:
        self._add_status_route()

        @dr_mcp_route("/billing/status", methods=["GET"])
        async def second_status(request: Request) -> Response:
            return JSONResponse({})

        with pytest.raises(ValueError, match="second_status"):
            DataRobotMCPServer(server_mcp, transport="streamable-http")

    @pytest.mark.usefixtures("no_url_prefix")
    def test_one_path_with_two_methods_is_two_routes(self, server_mcp: DataRobotMCP) -> None:
        self._add_status_route()

        @dr_mcp_route("/billing/status", methods=["DELETE"])
        async def clear_status(request: Request) -> Response:
            return JSONResponse({"cleared": True})

        client = self._client(server_mcp)

        assert client.get("/billing/status").json() == {"billing": "ok"}
        assert client.delete("/billing/status").json() == {"cleared": True}

    @pytest.mark.usefixtures("no_url_prefix")
    def test_a_server_built_twice_on_one_instance_is_not_a_clash(
        self, server_mcp: DataRobotMCP
    ) -> None:
        # The server's own routes are registered again by the second build; only a
        # project's route is ever refused.
        self._add_status_route()
        DataRobotMCPServer(server_mcp, transport="streamable-http")

        assert self._client(server_mcp).get("/billing/status").status_code == 200

    @pytest.mark.usefixtures("no_url_prefix")
    def test_the_servers_own_routes_are_still_served(self, server_mcp: DataRobotMCP) -> None:
        self._add_status_route()

        assert self._client(server_mcp).get("/metadata").status_code == 200


class TestWhatTheServerObjectAlreadyAllows:
    """``pre_server_start(mcp)`` hands a project the server object; FastMCP's own calls
    on it are the documented way to do these, so no API of ours wraps them.
    """

    async def test_an_mcp_middleware_added_to_the_server_sees_tool_calls(self) -> None:
        # GIVEN a server, and a tool and an MCP middleware of the project's
        mcp = DataRobotMCP(name="extension-test")
        DataRobotMCPServer(mcp, transport="stdio")

        @mcp.tool
        async def ping() -> str:
            return "pong"

        recorder = RecordToolCalls()
        mcp.add_middleware(recorder)

        # WHEN a client calls the tool
        async with Client(mcp) as client:
            await client.call_tool("ping", {})

        # THEN the middleware saw the call
        assert recorder.called == ["ping"]

    async def test_instructions_set_on_the_server_reach_the_client(self) -> None:
        mcp = DataRobotMCP(name="extension-test")
        DataRobotMCPServer(mcp, transport="stdio")
        mcp.instructions = "Use the billing tools for invoices."

        async with Client(mcp) as client:
            assert client.instructions == "Use the billing tools for invoices."
