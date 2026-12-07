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
"""MicrosoftGraphClient error mapping, site resolution and sharing, over a mock transport."""

import json
from collections.abc import AsyncIterator
from collections.abc import Callable
from unittest.mock import AsyncMock
from unittest.mock import patch

import httpx
import pytest

from datarobot_genai_mcp.drtools.core.clients import microsoft_graph
from datarobot_genai_mcp.drtools.core.clients.microsoft_graph import GRAPH_API_BASE
from datarobot_genai_mcp.drtools.core.clients.microsoft_graph import MicrosoftGraphClient
from datarobot_genai_mcp.drtools.core.clients.microsoft_graph import MicrosoftGraphError
from datarobot_genai_mcp.drtools.core.clients.microsoft_graph import validate_site_url

Handler = Callable[[httpx.Request], httpx.Response]


class GraphFake:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.handler: Handler = lambda request: httpx.Response(200, json={})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


@pytest.fixture
def fake() -> GraphFake:
    return GraphFake()


async def _client(fake: GraphFake, site_url: str | None = None) -> MicrosoftGraphClient:
    graph = MicrosoftGraphClient("tok", site_url=site_url)
    await graph._client.aclose()
    graph._client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return graph


@pytest.fixture
async def client(fake: GraphFake) -> AsyncIterator[MicrosoftGraphClient]:
    graph = await _client(fake)
    async with graph:
        yield graph


def _search_hits(*resources: dict) -> dict:
    return {"value": [{"hitsContainers": [{"hits": [{"resource": r} for r in resources]}]}]}


async def test_access_token_uses_microsoft_provider() -> None:
    with patch.object(
        microsoft_graph, "get_oauth_access_token_with_header_fallback", new_callable=AsyncMock
    ) as fallback:
        fallback.return_value = "ms-token"
        assert await microsoft_graph.get_microsoft_graph_access_token() == "ms-token"
    assert fallback.await_args.args[0] == "microsoft"


# --- site id resolution -----------------------------------------------------


async def test_root_site_id_error_is_mapped(fake: GraphFake) -> None:
    fake.handler = lambda r: httpx.Response(403)
    graph = await _client(fake)
    with pytest.raises(MicrosoftGraphError, match="Failed to get root site ID: Insufficient"):
        await graph._get_site_id()


async def test_site_id_from_url_is_cached(fake: GraphFake) -> None:
    fake.handler = lambda r: httpx.Response(200, json={"id": "site-123"})
    graph = await _client(fake, "https://contoso.sharepoint.com/sites/eng")
    assert await graph._get_site_id() == "site-123"
    assert await graph._get_site_id() == "site-123"
    assert len(fake.requests) == 1
    assert str(fake.requests[0].url) == f"{GRAPH_API_BASE}/sites/contoso.sharepoint.com:/sites/eng"


async def test_site_id_rejects_short_url(fake: GraphFake) -> None:
    graph = await _client(fake, "https://contoso.sharepoint.com")
    with pytest.raises(MicrosoftGraphError, match="Invalid SharePoint site URL"):
        await graph._get_site_id()
    assert fake.requests == []


async def test_site_id_from_url_error_is_mapped(fake: GraphFake) -> None:
    fake.handler = lambda r: httpx.Response(404)
    graph = await _client(fake, "https://contoso.sharepoint.com/sites/eng")
    with pytest.raises(MicrosoftGraphError, match="Failed to get site ID from URL.*HTTP 404"):
        await graph._get_site_id()


# --- _handle_http_error -----------------------------------------------------


@pytest.mark.parametrize(
    ("response", "suffix"),
    [
        (httpx.Response(400, json={"error": {"message": "Bad KQL"}}), ": Bad KQL"),
        (httpx.Response(400, json={}), ": Invalid request"),
        (httpx.Response(400, text="not json"), ": Invalid request parameters."),
        (httpx.Response(500), ": HTTP 500"),
    ],
)
async def test_search_error_messages(
    client: MicrosoftGraphClient, fake: GraphFake, response: httpx.Response, suffix: str
) -> None:
    fake.handler = lambda r: response
    with pytest.raises(MicrosoftGraphError) as exc:
        await client.search_content("q")
    assert str(exc.value) == f"Failed to search SharePoint content{suffix}"


# --- search_content ---------------------------------------------------------


async def test_search_scoped_to_explicit_site(
    client: MicrosoftGraphClient, fake: GraphFake
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"webUrl": "https://contoso.sharepoint.com/sites/eng"})
        return httpx.Response(
            200,
            json=_search_hits(
                {"@odata.type": "#microsoft.graph.site", "id": "s1", "displayName": "Eng"},
                {},
            ),
        )

    fake.handler = handler
    results = await client.search_content(
        "budget",
        site_id="site-1",
        entity_types=["bogus"],
        filters=["filetype:docx", "author:ada"],
        include_hidden_content=True,
        region="EUR",
        size=999,
        from_offset=-5,
    )

    assert [r.name for r in results] == ["Eng"]
    body = json.loads(fake.requests[1].content)["requests"][0]
    assert body["entityTypes"] == ["driveItem", "listItem"]
    assert body["query"]["queryString"] == (
        'path:"https://contoso.sharepoint.com/sites/eng" budget filetype:docx AND author:ada'
    )
    assert body["includeHiddenContent"] is True
    assert body["region"] == "EUR"
    assert body["size"] == 250
    assert body["from"] == 0


async def test_search_site_details_http_error_is_raised(
    client: MicrosoftGraphClient, fake: GraphFake
) -> None:
    fake.handler = lambda r: httpx.Response(403)
    with pytest.raises(MicrosoftGraphError, match="Failed to get site details for scoping"):
        await client.search_content("q", site_id="site-1")


async def test_search_site_details_other_error_falls_back_unscoped(
    client: MicrosoftGraphClient, fake: GraphFake
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="not json")
        return httpx.Response(200, json={"value": []})

    fake.handler = handler
    assert await client.search_content("q", site_id="site-1") == []
    body = json.loads(fake.requests[1].content)["requests"][0]
    assert body["query"]["queryString"] == "q"


async def test_search_resolves_site_from_site_url(fake: GraphFake) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"id": "site-9", "webUrl": ""})
        return httpx.Response(200, json={"value": []})

    fake.handler = handler
    graph = await _client(fake, "https://contoso.sharepoint.com/sites/eng")
    await graph.search_content("q")
    assert str(fake.requests[1].url) == f"{GRAPH_API_BASE}/sites/site-9"


@pytest.mark.parametrize(
    ("resource", "name", "drive_id"),
    [
        (
            {
                "@odata.type": "#microsoft.graph.listItem",
                "id": "li",
                "fields": {"Title": "Row title"},
                "parentReference": {"driveId": "d1", "id": "p1"},
            },
            "Row title",
            "d1",
        ),
        (
            {"@odata.type": "#microsoft.graph.list", "id": "l", "displayName": "Tasks"},
            "Tasks",
            None,
        ),
        (
            {"@odata.type": "#microsoft.graph.drive", "id": "d", "name": "Documents"},
            "Documents",
            None,
        ),
        (
            {
                "@odata.type": "#microsoft.graph.driveItem",
                "id": "f",
                "name": "a.docx",
                "parentReference": {"driveId": "d2"},
            },
            "a.docx",
            "d2",
        ),
    ],
)
async def test_search_transforms_resource_types(
    client: MicrosoftGraphClient, fake: GraphFake, resource: dict, name: str, drive_id: str | None
) -> None:
    fake.handler = lambda r: httpx.Response(200, json=_search_hits(resource))
    [item] = await client.search_content("q")
    assert item.name == name
    assert item.drive_id == drive_id


# --- personal drive ---------------------------------------------------------


async def test_personal_drive_id(client: MicrosoftGraphClient, fake: GraphFake) -> None:
    fake.handler = lambda r: httpx.Response(200, json={"id": "drive-me"})
    assert await client.get_personal_drive_id() == "drive-me"
    assert str(fake.requests[0].url) == f"{GRAPH_API_BASE}/me/drive"


@pytest.mark.parametrize(
    ("status", "message"),
    [(401, "Authentication failed"), (403, "cannot access personal OneDrive"), (500, "HTTP 500")],
)
async def test_personal_drive_id_errors(
    client: MicrosoftGraphClient, fake: GraphFake, status: int, message: str
) -> None:
    fake.handler = lambda r: httpx.Response(status)
    with pytest.raises(MicrosoftGraphError, match=message):
        await client.get_personal_drive_id()


# --- create_file / update metadata error mapping ----------------------------


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (
            httpx.Response(400, json={"error": {"message": "bad name"}}),
            "Bad request creating file: bad name",
        ),
        (httpx.Response(400, text="nope"), "Bad request: invalid parameters for file creation."),
        (httpx.Response(401), "Authentication failed. Access token may be expired or invalid."),
    ],
)
async def test_create_file_error_messages(
    client: MicrosoftGraphClient, fake: GraphFake, response: httpx.Response, message: str
) -> None:
    fake.handler = lambda r: response
    with pytest.raises(MicrosoftGraphError) as exc:
        await client.create_file("drive1", "a.txt", "hi")
    assert str(exc.value) == message


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (
            httpx.Response(400, json={"error": {"message": "bad col"}}),
            "Bad request updating metadata: bad col",
        ),
        (httpx.Response(400, text="nope"), "Bad request: invalid field names or values."),
        (httpx.Response(401), "Authentication failed. Access token may be expired or invalid."),
        (httpx.Response(409), "Conflict: item 'i1' may have been modified concurrently."),
        (httpx.Response(429), "Rate limit exceeded. Please try again later."),
    ],
)
async def test_update_metadata_error_messages(
    client: MicrosoftGraphClient, fake: GraphFake, response: httpx.Response, message: str
) -> None:
    fake.handler = lambda r: response
    with pytest.raises(MicrosoftGraphError) as exc:
        await client.update_item_metadata("i1", {"Title": "x"}, drive_id="d1")
    assert str(exc.value) == message


# --- share_item -------------------------------------------------------------


async def test_share_item_posts_invite(client: MicrosoftGraphClient, fake: GraphFake) -> None:
    fake.handler = lambda r: httpx.Response(200, json={"value": []})
    await client.share_item("f1", "d1", ["a@x.com", "b@x.com"], "write", send_invitation=False)
    request = fake.requests[0]
    assert str(request.url) == f"{GRAPH_API_BASE}/drives/d1/items/f1/invite"
    assert json.loads(request.content) == {
        "recipients": [{"email": "a@x.com"}, {"email": "b@x.com"}],
        "requireSignIn": True,
        "sendInvitation": False,
        "roles": ["write"],
    }


async def test_share_item_raises_on_api_error(
    client: MicrosoftGraphClient, fake: GraphFake
) -> None:
    fake.handler = lambda r: httpx.Response(400, text="invalidRequest")
    with pytest.raises(MicrosoftGraphError, match="Microsoft Graph API error 400: invalidRequest"):
        await client.share_item("f1", "d1", ["a@x.com"], "read", send_invitation=True)


# --- validate_site_url ------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "fragment"),
    [
        ("https:///sites/x.sharepoint.com", "must include a domain name"),
        ("https://sharepoint.com.evil.test/sites/x", "domain must end with 'sharepoint.com'"),
    ],
)
def test_validate_site_url_rejects_bad_domains(url: str, fragment: str) -> None:
    message = validate_site_url(url)
    assert message is not None
    assert fragment in message


def test_validate_site_url_accepts_sharepoint() -> None:
    assert validate_site_url("  https://contoso.sharepoint.com/sites/eng ") is None
