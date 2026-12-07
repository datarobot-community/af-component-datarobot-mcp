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
"""tavily_extract_text and the argument checks of the other Tavily tools."""

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest

from datarobot_genai_mcp.drmcputils.exceptions import ToolError
from datarobot_genai_mcp.drmcputils.exceptions import ToolErrorKind
from datarobot_genai_mcp.drtools.core.clients.tavily import TavilyExtractResults
from datarobot_genai_mcp.drtools.tavily.tools import tavily_crawl_site
from datarobot_genai_mcp.drtools.tavily.tools import tavily_extract_text
from datarobot_genai_mcp.drtools.tavily.tools import tavily_list_links
from datarobot_genai_mcp.drtools.tavily.tools import tavily_search_web

CLIENT = "datarobot_genai_mcp.drtools.core.clients.tavily.TavilyClient"


@pytest.fixture
def auth() -> Iterator[AsyncMock]:
    with patch(
        "datarobot_genai_mcp.drtools.tavily.tools.get_tavily_access_token",
        new_callable=AsyncMock,
        return_value="test-api-key",
    ) as token:
        yield token


async def test_extract_text_returns_flat_results(auth: AsyncMock) -> None:
    sdk_payload = {
        "results": [
            {
                "url": "https://docs.example.com/a",
                "raw_content": "# Title\nBody",
                "images": [{"url": "https://img/1.png", "description": "diagram"}],
                "favicon": "https://docs.example.com/favicon.ico",
            },
            {"url": "https://docs.example.com/b", "raw_content": None},
        ],
        "response_time": 1.25,
    }
    with patch(
        f"{CLIENT}.extract", return_value=TavilyExtractResults.from_tavily_sdk(sdk_payload)
    ) as extract:
        result = await tavily_extract_text(
            urls=["https://docs.example.com/a", "https://docs.example.com/b"],
            query="pricing",
            chunks_per_source=2,
            format="text",
            extract_depth="advanced",
        )

    extract.assert_called_once_with(
        urls=["https://docs.example.com/a", "https://docs.example.com/b"],
        query="pricing",
        chunks_per_source=2,
        extract_depth="advanced",
        format="text",
    )
    auth.assert_awaited_once()
    assert result["resultCount"] == 2
    assert result["responseTime"] == 1.25
    first, second = result["results"]
    assert first["raw_content"] == "# Title\nBody"
    assert first["images"] == [{"url": "https://img/1.png", "description": "diagram"}]
    assert first["favicon"] == "https://docs.example.com/favicon.ico"
    assert second == {"url": "https://docs.example.com/b", "raw_content": ""}


async def test_extract_text_accepts_single_url(auth: AsyncMock) -> None:
    with patch(
        f"{CLIENT}.extract", return_value=TavilyExtractResults.from_tavily_sdk({"results": []})
    ) as extract:
        result = await tavily_extract_text(urls="https://example.com")
    assert extract.call_args.kwargs["urls"] == "https://example.com"
    assert extract.call_args.kwargs["format"] == "markdown"
    assert extract.call_args.kwargs["extract_depth"] == "basic"
    assert result == {"results": [], "resultCount": 0, "responseTime": 0.0}


@pytest.mark.parametrize(
    ("tool", "kwargs", "message"),
    [
        (tavily_extract_text, {"urls": "  "}, "'urls' cannot be empty"),
        (tavily_extract_text, {"urls": []}, "'urls' list cannot be empty"),
        (tavily_extract_text, {"urls": ["https://a", " "]}, "URLs in list cannot be empty"),
        (tavily_extract_text, {"urls": "https://a", "query": " "}, "'query' cannot be empty"),
        (tavily_search_web, {"query": ""}, "'query' cannot be empty"),
        (tavily_list_links, {"url": " "}, "'url' cannot be empty"),
        (tavily_list_links, {"url": "https://a", "instructions": ""}, "'instructions' cannot"),
        (tavily_crawl_site, {"url": ""}, "'url' cannot be empty"),
        (tavily_crawl_site, {"url": "https://a", "instructions": " "}, "'instructions' cannot"),
    ],
)
async def test_tools_reject_empty_arguments(
    auth: AsyncMock, tool: Any, kwargs: dict[str, Any], message: str
) -> None:
    with pytest.raises(ToolError, match=message) as exc:
        await tool(**kwargs)
    assert exc.value.kind == ToolErrorKind.VALIDATION
    auth.assert_not_awaited()
