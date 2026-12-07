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
"""Both trailing-slash spellings reach every endpoint of the app drmcp actually serves.

``tests/drmcpbase/routes/test_trailing_slash.py`` proves the normalizer on hand-built
apps. This builds the drmcp server itself — its routes, its full middleware stack and
its MCP path — through the same options ``run`` hands to FastMCP, and speaks MCP to it.
"""

from collections.abc import Iterator

import pytest
from starlette.testclient import TestClient

from datarobot_genai_mcp.drmcp.core import config as config_module
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import DataRobotMCPServer
from datarobot_genai_mcp.drmcp.core.dr_mcp_server import get_http_app_options
from datarobot_genai_mcp.drmcp.core.mcp_instance import DataRobotMCP

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "slash-test", "version": "1"},
    },
}
MCP_HEADERS = {"accept": "application/json, text/event-stream"}

# Registered without a trailing slash (`/mcp`, `/metadata`) and with one
# (`/static/tools/`), so both directions of the rewrite are exercised.
MCP_SPELLINGS = ["/mcp", "/mcp/", "/mcp//"]
REST_SPELLINGS = ["/metadata", "/metadata/", "/static/tools", "/static/tools/"]


def _client() -> TestClient:
    mcp = DataRobotMCP(name="slash-test")
    DataRobotMCPServer(mcp, transport="streamable-http")
    return TestClient(mcp.http_app(**get_http_app_options()), follow_redirects=False)


@pytest.fixture
def url_prefix(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    # The config is cached module-wide; drop it so URL_PREFIX is read, and let
    # monkeypatch put the cached one back afterwards.
    prefix = "/custom/prefix"
    monkeypatch.setenv("URL_PREFIX", prefix + "/")
    monkeypatch.setattr(config_module, "_config", None)
    yield prefix


@pytest.fixture
def no_url_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("URL_PREFIX", raising=False)
    monkeypatch.delenv("MLOPS_RUNTIME_PARAM_URL_PREFIX", raising=False)
    monkeypatch.setattr(config_module, "_config", None)


@pytest.mark.usefixtures("no_url_prefix")
class TestServedAppWithoutPrefix:
    @pytest.mark.parametrize("path", MCP_SPELLINGS)
    def test_mcp_initialize_succeeds_on_every_spelling(self, path: str) -> None:
        # GIVEN the drmcp app as it is served
        with _client() as client:
            # WHEN an MCP client initializes on this spelling of the MCP path
            resp = client.post(path, json=INITIALIZE, headers=MCP_HEADERS)

        # THEN it is answered directly — a 307 would strand the client behind the gateway
        assert resp.status_code == 200, f"POST {path} → {resp.status_code}"
        assert "serverInfo" in resp.text

    @pytest.mark.parametrize("path", ["/", *REST_SPELLINGS])
    def test_rest_routes_answer_every_spelling(self, path: str) -> None:
        # GIVEN the drmcp app as it is served
        with _client() as client:
            # WHEN a REST route is requested with or without its trailing slash
            resp = client.get(path)

        # THEN it is served, not redirected
        assert resp.status_code == 200, f"GET {path} → {resp.status_code}"

    def test_unknown_path_is_still_not_found(self) -> None:
        # GIVEN the drmcp app as it is served
        with _client() as client:
            # WHEN a path no route registers is requested in either spelling
            statuses = {client.get(p).status_code for p in ("/nope", "/nope/")}

        # THEN the normalizer invents nothing: both are a plain 404
        assert statuses == {404}


class TestServedAppUnderUrlPrefix:
    @pytest.mark.parametrize("path", MCP_SPELLINGS)
    def test_mcp_initialize_succeeds_on_every_spelling(self, url_prefix: str, path: str) -> None:
        # GIVEN the drmcp app served under URL_PREFIX
        with _client() as client:
            # WHEN an MCP client initializes on this spelling of the prefixed MCP path
            resp = client.post(url_prefix + path, json=INITIALIZE, headers=MCP_HEADERS)

        # THEN it is answered directly
        assert resp.status_code == 200, f"POST {url_prefix + path} → {resp.status_code}"
        assert "serverInfo" in resp.text

    @pytest.mark.parametrize("path", ["", "/", *REST_SPELLINGS])
    def test_rest_routes_answer_every_spelling(self, url_prefix: str, path: str) -> None:
        # GIVEN the drmcp app served under URL_PREFIX
        with _client() as client:
            # WHEN a prefixed REST route is requested with or without its trailing slash
            resp = client.get(url_prefix + path)

        # THEN it is served, not redirected
        assert resp.status_code == 200, f"GET {url_prefix + path} → {resp.status_code}"

    # On a DataRobot workload the platform sets URL_PREFIX and then forwards requests
    # without it, and the readiness probe asks the container itself at "/". A custom
    # model receives the same requests with the prefix. Both have to be served.

    @pytest.mark.parametrize("path", MCP_SPELLINGS)
    def test_mcp_initialize_succeeds_without_the_prefix(self, url_prefix: str, path: str) -> None:
        # GIVEN the drmcp app served under URL_PREFIX
        with _client() as client:
            # WHEN an MCP client initializes on the MCP path with no prefix
            resp = client.post(path, json=INITIALIZE, headers=MCP_HEADERS)

        # THEN it is answered as under the prefix
        assert resp.status_code == 200, f"POST {path} → {resp.status_code}"
        assert "serverInfo" in resp.text

    @pytest.mark.parametrize("path", ["/", *REST_SPELLINGS])
    def test_rest_routes_answer_without_the_prefix(self, url_prefix: str, path: str) -> None:
        # GIVEN the drmcp app served under URL_PREFIX
        with _client() as client:
            # WHEN a REST route, the health check among them, is requested with no prefix
            resp = client.get(path)

        # THEN it is served
        assert resp.status_code == 200, f"GET {path} → {resp.status_code}"

    def test_unknown_path_is_still_not_found_without_the_prefix(self, url_prefix: str) -> None:
        # GIVEN the drmcp app served under URL_PREFIX
        with _client() as client:
            # WHEN a path no route has is requested with no prefix
            resp = client.get("/no-such-route")

        # THEN it is not found
        actual = resp.status_code
        expected = 404
        assert actual == expected
