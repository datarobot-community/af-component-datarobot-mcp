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

r"""``datarobot-mcp``: DataRobot's packaged MCP tools over stdio, for one user.

An MCP client (Claude Code, Claude Desktop, Cursor, VS Code) starts it once per session
and talks to it over stdin and stdout. ``docs/packaged-server.md`` has the command and
each client's configuration.

It serves DataRobot's own tools. The user's tool deployments and Prompt Management
prompts are opt-in (``--dynamic-tools``, ``--dynamic-prompts``), as they are in a
server built from the template.

Settings come from the flags, then the environment, then ``--env-file``, then the
defaults. They are applied before any server code is imported, because the server
reads its configuration once, at import.
"""

import argparse
import os
import sys
from collections.abc import Mapping
from collections.abc import MutableMapping
from collections.abc import Sequence

from datarobot_genai_mcp.drmcputils.token_sources import TOKEN_COMMAND_ENV
from datarobot_genai_mcp.drmcputils.token_sources import TOKEN_ENV
from datarobot_genai_mcp.drmcputils.token_sources import TOKEN_FILE_ENV
from datarobot_genai_mcp.drmcputils.token_sources import LocalTokenSource
from datarobot_genai_mcp.drmcputils.token_sources import NoLocalTokenSourceError
from datarobot_genai_mcp.drmcputils.token_sources import TokenSourceError
from datarobot_genai_mcp.drmcputils.token_sources import install_local_token_source
from datarobot_genai_mcp.drmcputils.token_sources import local_token_source_from_env

PROG = "datarobot-mcp"

# Categories that hold connector tools, which the packaged server never serves.
_CONNECTOR_CATEGORY_PREFIXES = ("dr_connector", "dr_web_search")

_EPILOG = f"""\
credentials (the first one set wins):
  {TOKEN_COMMAND_ENV}   a command that prints {{"token": "...", "expires_at": "..."}};
                            run again before the token expires
  {TOKEN_FILE_ENV}  a file holding the token; read again when it changes
  {TOKEN_ENV}       a DataRobot API key
  A token is never taken from the command line.

settings (the flags win over these):
  DATAROBOT_ENDPOINT        default https://app.datarobot.com/api/v2
  DATAROBOT_MCP_TOOLS       same as --tools
  DATAROBOT_MCP_MODE        same as --mode
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Serve DataRobot's own MCP tools over stdio, for one user.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--tools",
        metavar="TOKENS",
        help="serve only these tools: tool names, dr_* categories and buckets, "
        "comma-separated (e.g. dr_predictive,dr_use_cases); default every DataRobot tool",
    )
    parser.add_argument(
        "--mode",
        choices=("tools", "search"),
        help="tools lists every tool (default); search lists one tool_search and one call_tool",
    )
    parser.add_argument(
        "--dynamic-tools",
        action=argparse.BooleanOptionalAction,
        help="also serve your DataRobot tool deployments as tools (default: off)",
    )
    parser.add_argument(
        "--dynamic-prompts",
        action=argparse.BooleanOptionalAction,
        help="also serve your DataRobot Prompt Management prompts (default: off)",
    )
    parser.add_argument(
        "--env-file",
        metavar="PATH",
        help="read settings from this file; the environment and the flags win over it",
    )
    return parser


def apply_settings(
    args: argparse.Namespace,
    environ: MutableMapping[str, str],
    env_file_values: Mapping[str, str | None] | None = None,
) -> None:
    """Set the server's environment: flags > environment > ``--env-file`` > defaults."""
    for name, value in (env_file_values or {}).items():
        if value is not None:
            environ.setdefault(name, value)
    # One process, one user, one credential: the config strategy, always. The http
    # strategy reads request headers, which stdio doesn't have.
    environ["AUTH_RESOLUTION_STRATEGY"] = "config"
    environ.setdefault("MCP_SERVER_NAME", PROG)
    if args.tools is not None:
        environ["DATAROBOT_MCP_TOOLS"] = args.tools
    if args.mode is not None:
        environ["DATAROBOT_MCP_MODE"] = args.mode
    # Opt-in: with neither spelling of a flag the environment decides, and the
    # server's own default is off.
    for switched_on, name in (
        (args.dynamic_tools, "MCP_SERVER_REGISTER_DYNAMIC_TOOLS_ON_STARTUP"),
        (args.dynamic_prompts, "MCP_SERVER_REGISTER_DYNAMIC_PROMPTS_ON_STARTUP"),
    ):
        if switched_on is not None:
            environ[name] = "true" if switched_on else "false"


def check_settings(environ: Mapping[str, str]) -> None:
    """Reject settings the packaged server can't honour, before anything starts.

    Raises
    ------
    ValueError
        A connector tool or category in ``DATAROBOT_MCP_TOOLS``, or a mode other than
        ``tools`` or ``search``.
    """
    mode = environ.get("DATAROBOT_MCP_MODE", "").strip().lower()
    if mode and mode not in ("tools", "search"):
        raise ValueError(f"DATAROBOT_MCP_MODE must be 'tools' or 'search', not {mode!r}.")
    if connectors := connector_tokens(environ.get("DATAROBOT_MCP_TOOLS", "")):
        raise ValueError(
            f"{PROG} serves DataRobot's own tools only, and these are connector tools: "
            f"{', '.join(connectors)}."
        )


def connector_tokens(tools: str) -> list[str]:
    """Return the entries of a tools list that name connector tools or categories."""
    from datarobot_genai_mcp.drmcputils.categories import LEAF_CATEGORY_TOOLS

    connector_tools = {
        name
        for leaf, names in LEAF_CATEGORY_TOOLS.items()
        if str(leaf).startswith(_CONNECTOR_CATEGORY_PREFIXES)
        for name in names
    }
    entries = [entry.strip() for entry in tools.split(",") if entry.strip()]
    return [
        entry
        for entry in entries
        if entry.startswith(_CONNECTOR_CATEGORY_PREFIXES) or entry in connector_tools
    ]


def check_datarobot(endpoint: str, authorization: str, source: LocalTokenSource) -> str | None:
    """Return why DataRobot can't be used with this credential, or None when it can."""
    import requests

    url = f"{endpoint.rstrip('/')}/version/"
    try:
        response = requests.get(url, headers={"Authorization": authorization}, timeout=15)
    except requests.RequestException as e:
        return (
            f"Can't reach DataRobot at {endpoint} ({type(e).__name__}). "
            "Check DATAROBOT_ENDPOINT and your network."
        )
    if response.status_code in (401, 403):
        return (
            f"DataRobot at {endpoint} refused the credential from {source.env_var} "
            f"(HTTP {response.status_code}). Check that it is valid and not expired."
        )
    if not response.ok:
        return (
            f"DataRobot at {endpoint} answered HTTP {response.status_code} to /version/. "
            "Check DATAROBOT_ENDPOINT; it ends in /api/v2."
        )
    return None


def _fail(message: str, code: int) -> int:
    print(f"{PROG}: error: {message}", file=sys.stderr)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    """Run the packaged DataRobot MCP server over stdio. Returns the exit code."""
    args = build_parser().parse_args(argv)
    try:
        env_file_values = None
        if args.env_file:
            from dotenv import dotenv_values

            if not os.path.isfile(args.env_file):
                raise ValueError(f"--env-file {args.env_file!r} does not exist.")
            env_file_values = dotenv_values(args.env_file)
        apply_settings(args, os.environ, env_file_values)
        check_settings(os.environ)
        source = local_token_source_from_env(os.environ)
        token = source.get_token()
    except (NoLocalTokenSourceError, TokenSourceError, ValueError) as e:
        return _fail(str(e), code=2)

    # The server's modules read their configuration at import, so only now.
    from datarobot_genai_mcp.drmcputils.credentials import get_credentials

    endpoint = get_credentials().datarobot.datarobot_endpoint
    # DataRobot takes an API key as Bearer too, and a JWT only as Bearer.
    if problem := check_datarobot(endpoint, f"Bearer {token}", source):
        return _fail(problem, code=1)
    install_local_token_source(source)

    try:
        # These need FastMCP: without the drmcp-builtin extra they fail with the install hint.
        from datarobot_genai_mcp.drmcp import DatarobotPackagedTools
        from datarobot_genai_mcp.drmcp import create_mcp_server

        server = create_mcp_server(
            transport="stdio",
            packaged_tools=DatarobotPackagedTools(tools=os.environ.get("DATAROBOT_MCP_TOOLS")),
            enable_lineage_sync=False,
        )
    except (ImportError, ValueError) as e:
        return _fail(str(e), code=1)
    server.run()
    return 0
