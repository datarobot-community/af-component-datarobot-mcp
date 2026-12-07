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

"""Contract C-2: ``UpstreamSpec`` and its rules, the naming rule, and loading."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from datarobot_genai_mcp.drmcpbase.upstreams import OutboundAuth
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamConfigError
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamKind
from datarobot_genai_mcp.drmcpbase.upstreams import UpstreamSpec
from datarobot_genai_mcp.drmcpbase.upstreams import load_upstreams
from datarobot_genai_mcp.drmcpbase.upstreams import proxy_tool_name
from datarobot_genai_mcp.drmcpbase.upstreams import validate_upstreams

DEP = "6710f0c2a1b2c3d4e5f60718"
SNAPSHOT = [{"name": "search", "description": "Search.", "inputSchema": {"type": "object"}}]


def remote(**overrides: Any) -> dict[str, Any]:
    return {
        "id": "docs",
        "kind": "remote_mcp",
        "target": "https://docs.example.com/mcp",
        "namespace": "docs",
        "outbound_auth": "none",
        **overrides,
    }


def spec(**overrides: Any) -> UpstreamSpec:
    return UpstreamSpec.model_validate(remote(**overrides))


class TestEnums:
    def test_values_are_the_contract(self) -> None:
        assert [k.value for k in UpstreamKind] == [
            "remote_mcp",
            "dr_mcp_deployment",
            "stdio_package",
        ]
        assert [a.value for a in OutboundAuth] == ["minted", "caller_credential", "static", "none"]


class TestNaming:
    def test_short_names_are_namespace_and_tool(self) -> None:
        assert proxy_tool_name("jira", "search_issues") == "jira__search_issues"

    def test_long_names_are_cut_with_a_digest(self) -> None:
        tool = "t" * 80
        full = f"analytics_db__{tool}"
        name = proxy_tool_name("analytics_db", tool)
        assert len(name) == 63
        assert name == f"{full[:54]}_{hashlib.sha256(full.encode()).hexdigest()[:8]}"
        assert proxy_tool_name("analytics_db", tool + "x") != name


class TestRules:
    def test_a_plain_remote_upstream(self) -> None:
        s = spec(tool_snapshot=SNAPSHOT)
        assert s.kind == UpstreamKind.REMOTE_MCP
        assert s.node == "https://docs.example.com/mcp"
        assert s.published() == {
            "id": "docs",
            "kind": "remote_mcp",
            "target": "https://docs.example.com/mcp",
        }
        assert s.tool_snapshot and s.tool_snapshot[0].input_schema == {"type": "object"}

    def test_caller_credential_is_never_allowed(self) -> None:
        with pytest.raises(ValidationError, match="pass the caller's credential"):
            spec(outbound_auth="caller_credential")

    def test_minted_needs_a_snapshot(self) -> None:
        with pytest.raises(ValidationError, match="tool_snapshot"):
            spec(outbound_auth="minted")
        assert spec(outbound_auth="minted", tool_snapshot=SNAPSHOT).outbound_auth == "minted"

    def test_static_http_needs_its_credential_variable(self) -> None:
        with pytest.raises(ValidationError, match="credential_env"):
            spec(outbound_auth="static")
        assert (
            spec(outbound_auth="static", credential_env="DOCS_TOKEN").credential_env == "DOCS_TOKEN"
        )

    @pytest.mark.parametrize(
        "target",
        ["http://docs.example.com/mcp", "https://10.0.0.1/mcp", "https://localhost/mcp"],
    )
    def test_remote_target_must_be_public_https(self, target: str) -> None:
        with pytest.raises(ValidationError):
            spec(target=target)

    def test_allowlisted_host_from_the_context(self) -> None:
        data = remote(target="http://localhost:9000/mcp")
        s = UpstreamSpec.model_validate(data, context={"allowed_hosts": {"localhost"}})
        assert s.node == "http://localhost:9000/mcp"

    def test_deployment_target_is_an_id(self) -> None:
        s = spec(kind="dr_mcp_deployment", target=DEP)
        assert s.node == f"mcp-deployment/{DEP}"
        with pytest.raises(ValidationError, match="deployment id"):
            spec(kind="dr_mcp_deployment", target="not-an-id")

    def test_stdio_takes_static_or_none_only(self) -> None:
        base = {
            "kind": "stdio_package",
            "target": "mcp-server-fetch",
            "command": ["python", "-m", "mcp_server_fetch"],
        }
        assert spec(**base).node == "stdio/mcp-server-fetch"
        with pytest.raises(ValidationError, match="one process with one identity"):
            spec(**base, outbound_auth="minted", tool_snapshot=SNAPSHOT)
        with pytest.raises(ValidationError, match="env_from"):
            spec(**base, outbound_auth="static")
        github = spec(
            **{**base, "target": "github", "command": ["github-mcp-server", "stdio"]},
            outbound_auth="static",
            env_from={"GITHUB_PERSONAL_ACCESS_TOKEN": "GITHUB_PAT"},
        )
        assert github.env_from == {"GITHUB_PERSONAL_ACCESS_TOKEN": "GITHUB_PAT"}

    def test_stdio_needs_a_command_and_no_header_credential(self) -> None:
        with pytest.raises(ValidationError, match="needs a command"):
            spec(kind="stdio_package", target="fetch")
        with pytest.raises(ValidationError, match="env_from, not credential_env"):
            spec(kind="stdio_package", target="fetch", command=["fetch"], credential_env="X")

    def test_http_upstreams_take_no_command(self) -> None:
        with pytest.raises(ValidationError, match="stdio packages only"):
            spec(command=["x"])

    @pytest.mark.parametrize("bad", ["Docs", "1docs", "d" * 21, "do__cs", "do-cs"])
    def test_namespace_shape(self, bad: str) -> None:
        with pytest.raises(ValidationError):
            spec(namespace=bad)

    def test_allow_and_deny(self) -> None:
        s = spec(tools_allow=["a", "b"], tools_deny=["c"])
        assert (s.allows_tool("a"), s.allows_tool("c"), s.allows_tool("z")) == (True, False, False)
        with pytest.raises(ValidationError, match="both allowed and denied"):
            spec(tools_allow=["a"], tools_deny=["a"])

    def test_snapshot_names_are_unique(self) -> None:
        with pytest.raises(ValidationError, match="twice"):
            spec(tool_snapshot=[{"name": "a"}, {"name": "a"}])

    def test_unknown_fields_are_refused(self) -> None:
        with pytest.raises(ValidationError):
            spec(token="never-in-a-file")


class TestTogether:
    def test_ids_and_namespaces_are_unique(self) -> None:
        with pytest.raises(UpstreamConfigError, match="id 'docs'"):
            validate_upstreams([spec(), spec(namespace="other")], self_node=None)
        with pytest.raises(UpstreamConfigError, match="namespace 'docs'"):
            validate_upstreams([spec(), spec(id="other")], self_node=None)

    def test_an_upstream_that_is_this_server(self) -> None:
        s = spec(kind="dr_mcp_deployment", target=DEP)
        with pytest.raises(UpstreamConfigError, match="this server itself"):
            validate_upstreams([s], self_node=f"mcp-deployment/{DEP}")

    def test_global_mcp_proxy_route_is_refused_builtin_is_allowed(self) -> None:
        proxy = spec(target="https://app.datarobot.com/api/v2/genai/globalmcp/proxy/mcp")
        with pytest.raises(UpstreamConfigError, match="/proxy/mcp"):
            validate_upstreams([proxy], self_node=None)
        builtin = spec(target="https://app.datarobot.com/api/v2/genai/globalmcp/mcp")
        validate_upstreams([builtin], self_node=None)


class TestLoad:
    YAML = """
upstreams:
  - id: docs
    kind: remote_mcp
    target: https://docs.example.com/mcp
    namespace: docs
    outbound_auth: none
  - id: fetch
    kind: stdio_package
    target: mcp-server-fetch
    namespace: fetch
    outbound_auth: none
    command: [python, -m, mcp_server_fetch]
"""

    def test_from_a_file(self, tmp_path: Path) -> None:
        path = tmp_path / "upstreams.yaml"
        path.write_text(self.YAML)
        assert [s.id for s in load_upstreams(path)] == ["docs", "fetch"]

    def test_missing_file_is_none(self, tmp_path: Path) -> None:
        assert load_upstreams(tmp_path / "upstreams.yaml") == []

    def test_from_env_path_inline_yaml_and_json(self, tmp_path: Path) -> None:
        path = tmp_path / "ups.yml"
        path.write_text(self.YAML)
        assert len(load_upstreams(environ={"MCP_UPSTREAMS": str(path)})) == 2
        assert len(load_upstreams(environ={"MCP_UPSTREAMS": self.YAML})) == 2
        assert len(load_upstreams(environ={"MCP_UPSTREAMS": json.dumps([remote()])})) == 1
        assert load_upstreams(environ={}) == []

    def test_errors_name_the_upstream(self) -> None:
        with pytest.raises(UpstreamConfigError, match="MCP_UPSTREAMS, upstream 1"):
            load_upstreams(
                environ={"MCP_UPSTREAMS": json.dumps([remote(outbound_auth="caller_credential")])}
            )
        with pytest.raises(UpstreamConfigError, match="list of upstreams"):
            load_upstreams(environ={"MCP_UPSTREAMS": "just a string"})
        with pytest.raises(UpstreamConfigError, match="not valid"):
            load_upstreams(environ={"MCP_UPSTREAMS": "[unclosed"})

    def test_flow_style_yaml_is_read(self) -> None:
        text = (
            "[{id: docs, kind: remote_mcp, target: 'https://docs.example.com/mcp', "
            "namespace: docs, outbound_auth: none}]"
        )
        assert [s.id for s in load_upstreams(environ={"MCP_UPSTREAMS": text})] == ["docs"]

    def test_whitespace_around_a_target_is_dropped(self) -> None:
        specs = load_upstreams(
            environ={"MCP_UPSTREAMS": json.dumps([remote(target=" https://docs.example.com/mcp ")])}
        )
        assert specs[0].target == "https://docs.example.com/mcp"

    @pytest.mark.parametrize(
        "upstream",
        [
            # A URL with a password: the last key, which pydantic's own message quotes.
            {"id": "x", "kind": "remote_mcp", "namespace": "x", "outbound_auth": "none"}
            | {"target": "https://user:S3CRET@h.example/mcp"},
            # A bad env name next to a secret value.
            {
                "id": "x",
                "kind": "stdio_package",
                "target": "pkg",
                "namespace": "x",
                "outbound_auth": "none",
                "command": ["python"],
                "env": {"bad-name": "S3CRET"},
            },
        ],
    )
    def test_an_error_never_quotes_the_input(self, upstream: dict[str, Any]) -> None:
        with pytest.raises(UpstreamConfigError) as refused:
            load_upstreams(environ={"MCP_UPSTREAMS": json.dumps([upstream])})
        assert "MCP_UPSTREAMS, upstream 1" in str(refused.value)
        assert "S3CRET" not in str(refused.value)
