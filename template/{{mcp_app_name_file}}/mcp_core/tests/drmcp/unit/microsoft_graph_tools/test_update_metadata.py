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
"""microsoft_graph_update_metadata: context validation and result shaping."""

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from datarobot_genai_mcp.drmcputils.exceptions import ToolError
from datarobot_genai_mcp.drmcputils.exceptions import ToolErrorKind
from datarobot_genai_mcp.drtools.microsoft_graph.tools import microsoft_graph_create_file
from datarobot_genai_mcp.drtools.microsoft_graph.tools import microsoft_graph_update_metadata

MODULE = "datarobot_genai_mcp.drtools.microsoft_graph.tools"


@pytest.fixture
def token() -> Iterator[AsyncMock]:
    with patch(
        f"{MODULE}.get_microsoft_graph_access_token",
        new_callable=AsyncMock,
        return_value="test_token",
    ) as get_token:
        yield get_token


@pytest.fixture
def graph_client() -> Iterator[MagicMock]:
    client = MagicMock()
    client.update_item_metadata = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    with patch(f"{MODULE}.MicrosoftGraphClient", return_value=client) as cls:
        client.cls = cls
        yield client


async def test_update_drive_item_returns_selected_properties(
    token: AsyncMock, graph_client: MagicMock
) -> None:
    graph_client.update_item_metadata.return_value = {
        "id": "item1",
        "name": "renamed.docx",
        "webUrl": "https://contoso.sharepoint.com/renamed.docx",
        "description": "Q3 report",
        "size": 1234,
    }
    result = await microsoft_graph_update_metadata(
        item_id=" item1 ",
        fields_to_update={"name": "renamed.docx", "description": "Q3 report"},
        document_library_id="drive1",
    )

    graph_client.cls.assert_called_once_with(access_token="test_token")
    graph_client.update_item_metadata.assert_awaited_once_with(
        item_id="item1",
        fields_to_update={"name": "renamed.docx", "description": "Q3 report"},
        site_id=None,
        list_id=None,
        drive_id="drive1",
    )
    assert result == {
        "item_id": " item1 ",
        "context_type": "drive_item",
        "fields_updated": ["name", "description"],
        "document_library_id": "drive1",
        "id": "item1",
        "name": "renamed.docx",
        "webUrl": "https://contoso.sharepoint.com/renamed.docx",
        "description": "Q3 report",
    }


async def test_update_drive_item_with_sparse_response(
    token: AsyncMock, graph_client: MagicMock
) -> None:
    graph_client.update_item_metadata.return_value = {}
    result = await microsoft_graph_update_metadata(
        item_id="item1", fields_to_update={"name": "x"}, document_library_id="drive1"
    )
    assert set(result) == {"item_id", "context_type", "fields_updated", "document_library_id"}


async def test_update_list_item_returns_updated_fields(
    token: AsyncMock, graph_client: MagicMock
) -> None:
    graph_client.update_item_metadata.return_value = {"Status": "Done", "Owner": "Ada"}
    result = await microsoft_graph_update_metadata(
        item_id="42", fields_to_update={"Status": "Done"}, site_id="site1", list_id="list1"
    )
    assert result == {
        "item_id": "42",
        "context_type": "sharepoint_list_item",
        "fields_updated": ["Status"],
        "site_id": "site1",
        "list_id": "list1",
        "updated_fields": {"Status": "Done", "Owner": "Ada"},
    }


async def test_update_ignores_non_dict_response(token: AsyncMock, graph_client: MagicMock) -> None:
    graph_client.update_item_metadata.return_value = None
    result = await microsoft_graph_update_metadata(
        item_id="42", fields_to_update={"Status": "Done"}, site_id="s", list_id="l"
    )
    assert "updated_fields" not in result


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"item_id": " ", "fields_to_update": {"a": 1}}, "item_id is required"),
        ({"item_id": "1", "fields_to_update": {}}, "fields_to_update is required"),
        (
            {"item_id": "1", "fields_to_update": {"a": 1}, "site_id": "s"},
            "both site_id and list_id must be provided",
        ),
        (
            {"item_id": "1", "fields_to_update": {"a": 1}, "list_id": "l"},
            "both site_id and list_id must be provided",
        ),
        (
            {
                "item_id": "1",
                "fields_to_update": {"a": 1},
                "site_id": "s",
                "list_id": "l",
                "document_library_id": "d",
            },
            "Cannot specify both",
        ),
        ({"item_id": "1", "fields_to_update": {"a": 1}}, "Must specify either"),
    ],
)
async def test_update_rejects_bad_context(
    token: AsyncMock, graph_client: MagicMock, kwargs: dict[str, Any], message: str
) -> None:
    with pytest.raises(ToolError, match=message) as exc:
        await microsoft_graph_update_metadata(**kwargs)
    assert exc.value.kind == ToolErrorKind.VALIDATION
    token.assert_not_awaited()
    graph_client.update_item_metadata.assert_not_awaited()


async def test_update_raises_token_error(graph_client: MagicMock) -> None:
    auth_error = ToolError("not connected", kind=ToolErrorKind.AUTHENTICATION)
    with patch(
        f"{MODULE}.get_microsoft_graph_access_token",
        new_callable=AsyncMock,
        return_value=auth_error,
    ):
        with pytest.raises(ToolError) as exc:
            await microsoft_graph_update_metadata(
                item_id="1", fields_to_update={"a": 1}, document_library_id="d"
            )
    assert exc.value is auth_error
    graph_client.update_item_metadata.assert_not_awaited()


async def test_create_file_raises_token_error() -> None:
    auth_error = ToolError("not connected", kind=ToolErrorKind.AUTHENTICATION)
    with patch(
        f"{MODULE}.get_microsoft_graph_access_token",
        new_callable=AsyncMock,
        return_value=auth_error,
    ):
        with pytest.raises(ToolError) as exc:
            await microsoft_graph_create_file(file_name="a.txt", content_text="hello")
    assert exc.value is auth_error
