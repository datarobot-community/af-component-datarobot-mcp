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

"""Contract C-2: the request-time proxy chain (no-loops layer 2)."""

from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from datarobot_genai_mcp.drmcputils import proxy_chain
from datarobot_genai_mcp.drmcputils.proxy_chain import BUILTIN_NODE
from datarobot_genai_mcp.drmcputils.proxy_chain import PROXY_NODE
from datarobot_genai_mcp.drmcputils.proxy_chain import InboundChain
from datarobot_genai_mcp.drmcputils.proxy_chain import ProxyLoopError

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC)
DEP = "6710f0c2a1b2c3d4e5f60718"


class TestNodeIds:
    def test_the_wire_names(self) -> None:
        assert proxy_chain.VIA_HEADER == "x-datarobot-mcp-via"
        assert proxy_chain.VIA_META_KEY == "com.datarobot/via"
        assert proxy_chain.DEADLINE_META_KEY == "com.datarobot/deadline"
        assert proxy_chain.DEFAULT_MAX_HOPS == 3
        assert (PROXY_NODE, BUILTIN_NODE) == ("globalmcp/proxy", "globalmcp/mcp")

    def test_kinds(self) -> None:
        assert proxy_chain.deployment_node(DEP) == f"mcp-deployment/{DEP}"
        assert proxy_chain.workload_node("w1") == "mcp-workload/w1"
        assert proxy_chain.stdio_node("mcp-server-fetch") == "stdio/mcp-server-fetch"

    @pytest.mark.parametrize(
        "url,node",
        [
            ("https://app.datarobot.com/api/v2/genai/globalmcp/proxy/mcp", PROXY_NODE),
            ("https://app.datarobot.com/api-gw/genai/globalmcp/proxy/mcp/", PROXY_NODE),
            ("http://global-mcp:8000/proxy/mcp", PROXY_NODE),
            ("https://app.datarobot.com/api/v2/genai/globalmcp/mcp", BUILTIN_NODE),
            ("http://global-mcp.genai.svc:8000/mcp", BUILTIN_NODE),
            ("HTTPS://Team.Example.com/mcp/", "https://team.example.com/mcp"),
            ("https://team.example.com:8443/mcp", "https://team.example.com:8443/mcp"),
        ],
    )
    def test_remote_urls(self, url: str, node: str) -> None:
        assert proxy_chain.remote_mcp_node(url) == node

    def test_own_id_precedence(self) -> None:
        env = {"MLOPS_DEPLOYMENT_ID": DEP}
        assert proxy_chain.node_id(env) == f"mcp-deployment/{DEP}"
        assert proxy_chain.node_id({**env, "WORKLOAD_ID": "w1"}) == "mcp-workload/w1"
        assert proxy_chain.node_id({**env, "MCP_NODE_ID": " team-mcp "}) == "team-mcp"
        assert proxy_chain.node_id({}) is None

    @pytest.mark.parametrize("raw,hops", [("5", 5), ("0", 3), ("-1", 3), ("x", 3), ("", 3)])
    def test_max_hops(self, raw: str, hops: int) -> None:
        assert proxy_chain.max_hops({"MCP_PROXY_MAX_HOPS": raw}) == hops


class TestParse:
    def test_header_and_meta_forms(self) -> None:
        assert proxy_chain.parse_via(" a, b ,,c ") == ("a", "b", "c")
        assert proxy_chain.parse_via(["a", 3, " b "]) == ("a", "b")
        assert proxy_chain.parse_via(None) == ()

    @pytest.mark.parametrize("value", [5, True, 1.5, {"a": 1}, b"a,b"])
    def test_a_value_that_is_no_chain_reads_as_empty(self, value: object) -> None:
        # A client can put anything in _meta; it must not become an internal error.
        assert proxy_chain.parse_via(value) == ()  # type: ignore[arg-type]
        assert proxy_chain.format_via(("a", "b")) == "a,b"

    def test_hostile_header_is_bounded(self) -> None:
        chain = proxy_chain.parse_via(",".join(f"n{i}" for i in range(1000)))
        assert len(chain) == 33
        assert len(proxy_chain.parse_via("x" * 10_000)[0]) == 512

    def test_merge_keeps_order_and_drops_repeats_across_sources(self) -> None:
        assert proxy_chain.merge_chains(("a", "b"), ("b", "c")) == ("a", "b", "c")
        # A repeat inside one source is a loop already; keep it so the check sees it.
        assert proxy_chain.merge_chains(("a", "a")) == ("a", "a")


class TestCheck:
    def test_own_id_in_the_chain_is_a_loop(self) -> None:
        with pytest.raises(ProxyLoopError) as exc:
            proxy_chain.check(("globalmcp/proxy", "mcp-deployment/a"), "globalmcp/proxy")
        assert exc.value.code == "loop_detected"
        assert exc.value.path == ("globalmcp/proxy", "mcp-deployment/a", "globalmcp/proxy")
        assert "globalmcp/proxy -> mcp-deployment/a -> globalmcp/proxy" in str(exc.value)

    def test_repeat_without_self_is_a_loop(self) -> None:
        with pytest.raises(ProxyLoopError) as exc:
            proxy_chain.check(("a", "b", "a"), "c", max_hops=5)
        assert exc.value.code == "loop_detected"

    def test_three_hops_pass_four_do_not(self) -> None:
        proxy_chain.check(("a", "b", "c"), "d", max_hops=3)
        with pytest.raises(ProxyLoopError) as exc:
            proxy_chain.check(("a", "b", "c", "d"), "e", max_hops=3)
        assert exc.value.code == "too_many_hops"


class TestDeadline:
    def test_round_trip(self) -> None:
        text = proxy_chain.format_deadline(NOW)
        assert text == "2026-10-16T12:00:00.000Z"
        assert proxy_chain.parse_deadline(text) == NOW

    @pytest.mark.parametrize("value", [None, "", "soon", 5])
    def test_unreadable_is_no_deadline(self, value: object) -> None:
        assert proxy_chain.parse_deadline(value) is None

    def test_passed_deadline_is_refused(self) -> None:
        chain = InboundChain(via=("a",), deadline=NOW, self_id="b")
        with pytest.raises(ProxyLoopError) as exc:
            chain.check(now=NOW)
        assert exc.value.code == "deadline_exceeded"
        chain.check(now=NOW - timedelta(seconds=1))

    def test_outbound_deadline_is_the_nearer_one(self) -> None:
        chain = InboundChain(deadline=NOW + timedelta(seconds=10))
        assert chain.outbound_deadline(30, now=NOW) == NOW + timedelta(seconds=10)
        assert chain.outbound_deadline(5, now=NOW) == NOW + timedelta(seconds=5)
        assert InboundChain().outbound_deadline(None, now=NOW) is None
        assert chain.remaining_s(30, now=NOW) == 10
        assert chain.remaining_s(30, now=NOW + timedelta(seconds=20)) == 0


class TestInboundChain:
    def test_from_request_reads_header_and_meta(self) -> None:
        chain = InboundChain.from_request(
            {"X-DataRobot-MCP-Via": "globalmcp/proxy"},
            {
                "com.datarobot/via": ["globalmcp/proxy", "team"],
                "com.datarobot/deadline": "2026-10-16T12:00:00Z",
            },
            self_id="me",
        )
        assert chain.via == ("globalmcp/proxy", "team")
        assert chain.deadline == NOW
        assert chain.outbound() == ("globalmcp/proxy", "team", "me")

    def test_current_chain_outside_a_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MCP_NODE_ID", "me")
        assert proxy_chain.current_chain() == InboundChain(self_id="me")
        assert proxy_chain.outbound_headers() == {"x-datarobot-mcp-via": "me"}

    def test_outbound_headers_and_meta(self) -> None:
        token = proxy_chain.set_current_chain(
            InboundChain(
                via=("globalmcp/proxy",), deadline=NOW + timedelta(seconds=10), self_id="me"
            )
        )
        try:
            assert proxy_chain.outbound_headers() == {"x-datarobot-mcp-via": "globalmcp/proxy,me"}
            assert proxy_chain.outbound_meta(60, now=NOW) == {
                "com.datarobot/via": ["globalmcp/proxy", "me"],
                "com.datarobot/deadline": "2026-10-16T12:00:10.000Z",
            }
        finally:
            proxy_chain.reset_current_chain(token)

    def test_nothing_to_send(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("MCP_NODE_ID", "WORKLOAD_ID", "MLOPS_DEPLOYMENT_ID"):
            monkeypatch.delenv(name, raising=False)
        assert proxy_chain.outbound_headers() == {}
        assert proxy_chain.outbound_meta() == {}
