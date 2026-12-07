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
"""GoogleDriveClient listing, query building, downloads and sharing, over a mock transport."""

import json
from collections.abc import AsyncIterator
from collections.abc import Callable
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import httpx
import pytest

from datarobot_genai_mcp.drtools.core.clients import gdrive
from datarobot_genai_mcp.drtools.core.clients.gdrive import DEFAULT_FIELDS
from datarobot_genai_mcp.drtools.core.clients.gdrive import GOOGLE_DRIVE_FOLDER_MIME
from datarobot_genai_mcp.drtools.core.clients.gdrive import GoogleDriveClient
from datarobot_genai_mcp.drtools.core.clients.gdrive import GoogleDriveError

BASE = "https://www.googleapis.com/drive/v3/files"
Handler = Callable[[httpx.Request], httpx.Response]


class DriveFake:
    """Records requests and answers them through a handler."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.handler: Handler = lambda request: httpx.Response(200, json={})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


@pytest.fixture
def fake() -> DriveFake:
    return DriveFake()


@pytest.fixture
async def client(fake: DriveFake) -> AsyncIterator[GoogleDriveClient]:
    drive = GoogleDriveClient("tok")
    await drive._client.aclose()
    drive._client = httpx.AsyncClient(
        base_url=BASE,
        headers={"Authorization": "Bearer tok"},
        transport=httpx.MockTransport(fake),
    )
    async with drive:
        yield drive


def _file(file_id: str, mime: str = "text/plain") -> dict[str, str]:
    return {"id": file_id, "name": f"{file_id}.txt", "mimeType": mime}


# --- token -------------------------------------------------------------------


async def test_get_gdrive_access_token_uses_google_provider() -> None:
    with patch.object(
        gdrive, "get_oauth_access_token_with_header_fallback", new_callable=AsyncMock
    ) as fallback:
        fallback.return_value = "google-token"
        assert await gdrive.get_gdrive_access_token() == "google-token"
    fallback.assert_awaited_once_with(
        "google", display_name="Google", access_token_header_segment="google-drive"
    )


# --- query building ----------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "folder_id", "expected"),
    [
        (None, None, None),
        ("", None, None),
        (None, "f1", "'f1' in parents"),
        ("report", None, "name contains 'report'"),
        ("it's", None, "name contains 'it\\'s'"),
        ("a\\b", None, "name contains 'a\\\\b'"),
        ("report", "f1", "name contains 'report' and 'f1' in parents"),
        ("mimeType = 'x'", None, "mimeType = 'x'"),
        ("'f2' in parents", "f1", "'f2' in parents"),
    ],
)
def test_build_query(query: str | None, folder_id: str | None, expected: str | None) -> None:
    assert GoogleDriveClient("tok")._build_query(query, folder_id) == expected


# --- list_files --------------------------------------------------------------


@pytest.mark.parametrize(
    ("page_size", "limit", "message"),
    [
        (0, 10, "page size must be positive"),
        (10, 0, "limit must be positive"),
        (10, 5, "limit must be bigger than or equal to page size"),
        (10, 15, "limit must be multiplication of page size"),
    ],
)
async def test_list_files_validates_sizes(
    client: GoogleDriveClient, page_size: int, limit: int, message: str
) -> None:
    with pytest.raises(GoogleDriveError, match=message):
        await client.list_files(page_size=page_size, limit=limit)


async def test_list_files_follows_pages_until_limit(
    client: GoogleDriveClient, fake: DriveFake
) -> None:
    pages = {
        None: {"files": [_file("a"), _file("b")], "nextPageToken": "p2"},
        "p2": {"files": [_file("c"), _file("d")], "nextPageToken": "p3"},
    }
    fake.handler = lambda r: httpx.Response(200, json=pages[r.url.params.get("pageToken")])

    result = await client.list_files(page_size=2, limit=4, query="report")

    assert [f.id for f in result.files] == ["a", "b", "c", "d"]
    assert result.next_page_token == "p3"
    first = fake.requests[0].url.params
    assert first["pageSize"] == "2"
    assert first["q"] == "name contains 'report'"
    assert first["fields"] == DEFAULT_FIELDS
    assert first["orderBy"] == "modifiedTime desc"
    assert first["supportsAllDrives"] == "true"
    assert "pageToken" not in first
    assert fake.requests[1].url.params["pageToken"] == "p2"


async def test_list_files_stops_when_no_next_page(
    client: GoogleDriveClient, fake: DriveFake
) -> None:
    fake.handler = lambda r: httpx.Response(200, json={"files": [_file("a")]})
    result = await client.list_files(page_size=10, limit=100, page_token="start")
    assert [f.id for f in result.files] == ["a"]
    assert result.next_page_token is None
    assert len(fake.requests) == 1
    assert fake.requests[0].url.params["pageToken"] == "start"
    assert "q" not in fake.requests[0].url.params


async def test_list_files_caps_page_size(client: GoogleDriveClient, fake: DriveFake) -> None:
    fake.handler = lambda r: httpx.Response(200, json={"files": []})
    await client.list_files(page_size=200, limit=200)
    assert fake.requests[0].url.params["pageSize"] == "100"


async def test_list_files_raises_on_http_error(client: GoogleDriveClient, fake: DriveFake) -> None:
    fake.handler = lambda r: httpx.Response(500, json={"error": "x"})
    with pytest.raises(httpx.HTTPStatusError):
        await client.list_files(page_size=10, limit=10)


async def test_list_files_recursive_walks_subfolders(
    client: GoogleDriveClient, fake: DriveFake
) -> None:
    tree = {
        "'root1' in parents": [_file("sub", GOOGLE_DRIVE_FOLDER_MIME), _file("top")],
        "'sub' in parents": [_file("deep")],
    }
    fake.handler = lambda r: httpx.Response(200, json={"files": tree[r.url.params["q"]]})

    result = await client.list_files(
        page_size=10, limit=10, folder_id="root1", recursive=True, page_token="keep"
    )

    assert [f.id for f in result.files] == ["sub", "top", "deep"]
    assert result.next_page_token == "keep"
    assert [r.url.params["q"] for r in fake.requests] == ["'root1' in parents", "'sub' in parents"]


async def test_list_files_recursive_stops_at_limit(
    client: GoogleDriveClient, fake: DriveFake
) -> None:
    fake.handler = lambda r: httpx.Response(
        200,
        json={"files": [_file(f"f{i}", GOOGLE_DRIVE_FOLDER_MIME) for i in range(3)]},
    )
    result = await client.list_files(page_size=2, limit=2, folder_id="root1", recursive=True)
    assert len(result.files) == 2
    assert len(fake.requests) == 1


# --- metadata / export / download error mapping -------------------------------


@pytest.mark.parametrize(
    ("status", "message"),
    [(404, "not found"), (403, "Permission denied"), (429, "Rate limit")],
)
async def test_get_file_metadata_maps_errors(
    client: GoogleDriveClient, fake: DriveFake, status: int, message: str
) -> None:
    fake.handler = lambda r: httpx.Response(status)
    with pytest.raises(GoogleDriveError, match=message):
        await client.get_file_metadata("f1")


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (404, "not found"),
        (403, "access to export"),
        (400, "Cannot export file 'f1' to format 'text/markdown'"),
        (429, "Rate limit"),
    ],
)
async def test_export_maps_errors(
    client: GoogleDriveClient, fake: DriveFake, status: int, message: str
) -> None:
    fake.handler = lambda r: httpx.Response(status)
    with pytest.raises(GoogleDriveError, match=message):
        await client._export_workspace_file("f1", "text/markdown")


async def test_export_returns_text(client: GoogleDriveClient, fake: DriveFake) -> None:
    fake.handler = lambda r: httpx.Response(200, text="# Doc")
    assert await client._export_workspace_file("f1", "text/markdown") == "# Doc"
    assert fake.requests[0].url.path.endswith("/f1/export")
    assert fake.requests[0].url.params["mimeType"] == "text/markdown"


@pytest.mark.parametrize(
    ("status", "message"),
    [(404, "not found"), (403, "access to download"), (429, "Rate limit")],
)
async def test_download_maps_errors(
    client: GoogleDriveClient, fake: DriveFake, status: int, message: str
) -> None:
    fake.handler = lambda r: httpx.Response(status)
    with pytest.raises(GoogleDriveError, match=message):
        await client._download_file_bytes("f1")


async def test_download_file_decodes_utf8(client: GoogleDriveClient, fake: DriveFake) -> None:
    fake.handler = lambda r: httpx.Response(200, content="héllo".encode())
    assert await client._download_file("f1") == "héllo"
    assert fake.requests[0].url.params["alt"] == "media"


# --- PDF extraction ----------------------------------------------------------


def test_extract_text_from_pdf_joins_non_empty_pages() -> None:
    pages = [MagicMock(), MagicMock(), MagicMock()]
    pages[0].extract_text.return_value = "Page one"
    pages[1].extract_text.return_value = ""
    pages[2].extract_text.return_value = "Page three"
    with patch.object(gdrive, "PdfReader", return_value=MagicMock(pages=pages)):
        text = GoogleDriveClient("tok")._extract_text_from_pdf(b"%PDF")
    assert text == "Page one\n\nPage three"


def test_extract_text_from_invalid_pdf_raises() -> None:
    with pytest.raises(GoogleDriveError, match="Failed to extract text from PDF"):
        GoogleDriveClient("tok")._extract_text_from_pdf(b"not a pdf")


# --- manage_access -----------------------------------------------------------


async def test_manage_access_add(client: GoogleDriveClient, fake: DriveFake) -> None:
    fake.handler = lambda r: httpx.Response(200, json={"id": "perm-new"})
    perm = await client.manage_access(
        file_id="f1", action="add", role="reader", email_address="ada@example.com"
    )
    assert perm == "perm-new"
    request = fake.requests[0]
    assert request.method == "POST"
    assert request.url.path.endswith("/f1/permissions")
    assert json.loads(request.content) == {
        "type": "user",
        "role": "reader",
        "emailAddress": "ada@example.com",
    }
    assert request.url.params["sendNotificationEmail"] == "false"


async def test_manage_access_update(client: GoogleDriveClient, fake: DriveFake) -> None:
    fake.handler = lambda r: httpx.Response(200, json={})
    perm = await client.manage_access(
        file_id="f1", action="update", role="owner", permission_id="p1", transfer_ownership=True
    )
    assert perm == "p1"
    request = fake.requests[0]
    assert request.method == "PATCH"
    assert request.url.path.endswith("/f1/permissions/p1")
    assert json.loads(request.content) == {"role": "owner"}
    assert request.url.params["transferOwnership"] == "true"


async def test_manage_access_remove(client: GoogleDriveClient, fake: DriveFake) -> None:
    fake.handler = lambda r: httpx.Response(204)
    assert await client.manage_access(file_id="f1", action="remove", permission_id="p1") == "p1"
    assert fake.requests[0].method == "DELETE"


async def test_manage_access_surfaces_api_error(client: GoogleDriveClient, fake: DriveFake) -> None:
    fake.handler = lambda r: httpx.Response(403, text="insufficientFilePermissions")
    with pytest.raises(GoogleDriveError, match="Drive API error 403: insufficientFilePermissions"):
        await client.manage_access(file_id="f1", action="remove", permission_id="p1")


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"file_id": " ", "action": "add"}, "'file_id' cannot be empty"),
        ({"file_id": "f1", "action": "add", "role": "reader"}, "'email_address' is required"),
        ({"file_id": "f1", "action": "update", "role": "reader"}, "'permission_id' is required"),
        ({"file_id": "f1", "action": "remove"}, "'permission_id' is required"),
        (
            {"file_id": "f1", "action": "add", "email_address": "a@b.c"},
            "'role' is required",
        ),
        ({"file_id": "f1", "action": "share", "role": "reader"}, "Invalid action 'share'"),
    ],
)
async def test_manage_access_validates(
    client: GoogleDriveClient, fake: DriveFake, kwargs: dict, message: str
) -> None:
    with pytest.raises(GoogleDriveError, match=message):
        await client.manage_access(**kwargs)
    assert fake.requests == []
