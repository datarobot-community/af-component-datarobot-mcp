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

"""``datarobot-mcp`` end to end: an MCP client starts it over stdio, against a mock DataRobot.

The mock judges credentials the way the gateway does (a JWT only as ``Bearer``, a key
as ``Bearer`` or ``Token``), so every call proves the scheme as well as the token.
"""

import asyncio
import base64
import json
import os
import shlex
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from datarobot_genai_mcp.drmcp.packaged_server import build_packaged_server
from datarobot_genai_mcp.drmcp.packaged_server import run_sync

KEY = "NjE2ZGQ5ZjE5YjNkYjQ0YzZkMGE3YmM2OmFiY2RlZg"


def _jwt() -> str:
    def segment(obj: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{segment({'alg': 'RS256'})}.{segment({'sub': 'local-user'})}.c2ln"


JWT = _jwt()
KINDS = {KEY: "key", JWT: "jwt"}


class _MockDataRobot(BaseHTTPRequestHandler):
    seen: list[tuple[str, str]] = []
    revoked: bool = False

    def do_GET(self) -> None:  # noqa: N802 - the BaseHTTPRequestHandler hook
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        type(self).seen.append((self.path.split("?")[0], f"{scheme} {token}"))
        accepted = {"key": ("Bearer", "Token"), "jwt": ("Bearer",)}.get(KINDS.get(token, ""), ())
        if type(self).revoked or scheme not in accepted:
            return self._json(401, {"message": "Invalid credentials"})
        if self.path.startswith("/api/v2/version/"):
            return self._json(200, {"versionString": "2.99"})
        if self.path.startswith("/api/v2/useCases/"):
            return self._json(200, {"data": [{"id": "uc-1", "name": "Churn"}]})
        return self._json(404, {"message": "Not found"})

    def _json(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def datarobot() -> Iterator[str]:
    """Serve the mock DataRobot API; yield its endpoint."""
    _MockDataRobot.seen = []
    _MockDataRobot.revoked = False
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockDataRobot)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/api/v2"
    server.shutdown()


def _environment(endpoint: str, **settings: str) -> dict[str, str]:
    """Build the test's environment without any DataRobot or server settings, plus *settings*."""
    clean = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("DATAROBOT_", "MCP_", "OTEL_", "ENABLE_", "AUTH_"))
    }
    return {**clean, "DATAROBOT_ENDPOINT": endpoint, **settings}


async def _session(env: dict[str, str], cwd: Path, *flags: str) -> tuple[set[str], str]:
    """Start datarobot-mcp over stdio; return the tool names and the use-case listing."""
    transport = StdioTransport(
        command=sys.executable,
        args=["-m", "datarobot_genai_mcp.drmcp", *flags],
        env=env,
        cwd=str(cwd),
    )
    async with Client(transport) as client:
        names = {tool.name for tool in await client.list_tools()}
        listing = ""
        if "datarobot_usecases_list" in names:
            result = await client.call_tool("datarobot_usecases_list", {})
            listing = json.dumps(result.structured_content or result.data)
        return names, listing


def _all_packaged(tools: str | None = None) -> set[str]:
    server = build_packaged_server(tools=tools)
    return {tool.name for tool in run_sync(server.list_tools(run_middleware=False))}


def test_serves_the_packaged_tools_with_an_api_key(datarobot: str, tmp_path: Path) -> None:
    # GIVEN a user's API key; dynamic tools and prompts on, which the mock doesn't serve
    env = _environment(datarobot, DATAROBOT_API_TOKEN=KEY)

    # WHEN an MCP client starts the server and calls a tool
    names, listing = asyncio.run(_session(env, tmp_path, "--dynamic-tools", "--dynamic-prompts"))

    # THEN it lists every DataRobot tool, calls DataRobot with the key as Token,
    # and the missing dynamic endpoints did not stop it starting
    assert names == _all_packaged()
    assert "Churn" in listing
    assert ("/api/v2/useCases/", f"Bearer {KEY}") in _MockDataRobot.seen


def test_tool_deployments_and_prompts_are_opt_in(datarobot: str, tmp_path: Path) -> None:
    env = _environment(datarobot, DATAROBOT_API_TOKEN=KEY)

    # WHEN the server starts with no flags, and then with both switched on
    asyncio.run(_session(env, tmp_path))
    asked_by_default = {path for path, _ in _MockDataRobot.seen}
    asyncio.run(_session(env, tmp_path, "--dynamic-tools", "--dynamic-prompts"))
    asked_when_on = {path for path, _ in _MockDataRobot.seen} - asked_by_default

    # THEN only the flags make it ask DataRobot for deployments and prompts
    assert asked_by_default == {"/api/v2/version/", "/api/v2/useCases/"}
    assert {"/api/v2/deployments/", "/api/v2/genai/promptTemplates/"} <= asked_when_on


def test_search_mode(datarobot: str, tmp_path: Path) -> None:
    env = _environment(datarobot, DATAROBOT_API_TOKEN=KEY, DATAROBOT_MCP_MODE="search")

    names, _ = asyncio.run(_session(env, tmp_path, "--no-dynamic-tools", "--no-dynamic-prompts"))

    assert names == {"tool_search", "call_tool"}


def test_a_tools_allowlist(datarobot: str, tmp_path: Path) -> None:
    env = _environment(datarobot, DATAROBOT_API_TOKEN=KEY, DATAROBOT_MCP_TOOLS="dr_predictive")

    names, _ = asyncio.run(_session(env, tmp_path, "--no-dynamic-tools", "--no-dynamic-prompts"))

    assert names == _all_packaged("dr_predictive")


def test_a_flag_wins_over_the_environment(datarobot: str, tmp_path: Path) -> None:
    env = _environment(datarobot, DATAROBOT_API_TOKEN=KEY, DATAROBOT_MCP_TOOLS="dr_predictive")

    names, listing = asyncio.run(
        _session(env, tmp_path, "--tools", "dr_use_cases", "--no-dynamic-tools")
    )

    assert names == {"datarobot_usecases_list", "usecases_list_assets"}
    assert "Churn" in listing


def test_a_token_command_sends_its_jwt_as_bearer(datarobot: str, tmp_path: Path) -> None:
    # GIVEN only a token command, which prints a short-lived JWT
    script = (
        "import json, time; "
        f"print(json.dumps({{'token': {JWT!r}, 'expires_at': time.time() + 3600}}))"
    )
    env = _environment(
        datarobot, DATAROBOT_TOKEN_COMMAND=shlex.join([sys.executable, "-c", script])
    )

    # WHEN a tool is called
    _, listing = asyncio.run(_session(env, tmp_path, "--tools", "dr_use_cases"))

    # THEN DataRobot got the command's token, as Bearer
    assert "Churn" in listing
    assert ("/api/v2/useCases/", f"Bearer {JWT}") in _MockDataRobot.seen


def test_a_revoked_key_stops_it_with_a_clear_message(datarobot: str, tmp_path: Path) -> None:
    _MockDataRobot.revoked = True

    completed = subprocess.run(
        [sys.executable, "-m", "datarobot_genai_mcp.drmcp"],
        env=_environment(datarobot, DATAROBOT_API_TOKEN=KEY),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 1
    assert "refused the credential from DATAROBOT_API_TOKEN (HTTP 401)" in completed.stderr
    assert KEY not in completed.stderr
