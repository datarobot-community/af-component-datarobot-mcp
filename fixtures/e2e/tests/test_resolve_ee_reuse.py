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
"""Reuse of the shared CI execution environment pins the version built for the hash."""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

import pick_ee_name
import pytest
import resolve_ee_reuse

ENDPOINT = "https://dr.example/api/v2"
NAME = "ci-e2e-mcp-server-docker-ee"
EE_ID = "6b18597030ddd1947ccc4323"
VERSION_ID = "6937a1b2c3d4e5f6a7b8c9d0"
OTHER_VERSION_ID = "6937ffffffffffffffffffff"
HASH = "14e569f181a280ed"
EE_TYPE = "datarobot:index/executionEnvironment:ExecutionEnvironment"


class FakeApi:
    """Answers the DataRobot routes the helpers call, and records every call."""

    def __init__(self, description: str, version_status: str = "success") -> None:
        self.environment = {
            "id": EE_ID,
            "name": NAME,
            "description": description,
            # Another run's build may be the latest: reuse must not look at it.
            "latestVersion": {"id": OTHER_VERSION_ID, "buildStatus": "processing"},
        }
        self.version_status = version_status
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, method: str, url: str, payload: dict | None = None) -> dict:
        self.calls.append((method, url, payload))
        if method == "GET" and "/versions/" in url and "?" not in url:
            return {
                "id": url.rstrip("/").rsplit("/", 1)[-1],
                "buildStatus": self.version_status,
            }
        if method == "GET" and "/versions/" in url:
            return {"data": []}
        if method == "GET" and url.startswith(f"{ENDPOINT}/executionEnvironments/?"):
            return {"data": [self.environment]}
        if method == "GET" and url.endswith("/account/info/"):
            return {"uid": "u1"}
        if method == "PATCH":
            self.environment["description"] = payload["description"]
            return {}
        raise AssertionError(f"unexpected call {method} {url}")


def _marked() -> str:
    return resolve_ee_reuse.format_description(HASH, VERSION_ID)


def _state(*resources: dict) -> dict:
    return {"version": 3, "deployment": {"resources": list(resources)}}


def _ee_resource(environment_id: str, version_id: str) -> dict:
    return {"type": EE_TYPE, "id": environment_id, "outputs": {"versionId": version_id}}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATAROBOT_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("DATAROBOT_API_TOKEN", "test-token")


def _resolve(monkeypatch, api: FakeApi, capsys, context_hash: str = HASH) -> str:
    monkeypatch.setattr(resolve_ee_reuse, "_api_request", api)
    argv = ["resolve", "--name", NAME, "--context-hash", context_hash]
    assert resolve_ee_reuse.main(argv) == 0
    return capsys.readouterr().out.strip()


def test_reuse_prints_the_environment_and_the_version_built_for_the_hash(
    env, monkeypatch, capsys
) -> None:
    api = FakeApi(_marked())

    assert _resolve(monkeypatch, api, capsys) == f"{EE_ID} {VERSION_ID}"
    assert (
        "GET",
        f"{ENDPOINT}/executionEnvironments/{EE_ID}/versions/{VERSION_ID}/",
        None,
    ) in api.calls


def test_description_without_a_version_is_no_match(env, monkeypatch, capsys) -> None:
    """Marked before versions were pinned: build, and the new mark adds the version."""
    api = FakeApi(f"CI shared EE for MCP server (context-hash={HASH})")

    assert _resolve(monkeypatch, api, capsys) == ""


def test_other_hash_is_no_match(env, monkeypatch, capsys) -> None:
    assert _resolve(monkeypatch, FakeApi(_marked()), capsys, "0000000000000000") == ""


def test_pinned_version_that_did_not_build_is_no_match(
    env, monkeypatch, capsys
) -> None:
    api = FakeApi(_marked(), version_status="failed")

    assert _resolve(monkeypatch, api, capsys) == ""


def test_api_error_falls_back_to_building(env, monkeypatch, capsys) -> None:
    def refused(*_args, **_kwargs):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(resolve_ee_reuse, "_api_request", refused)

    assert (
        resolve_ee_reuse.main(["resolve", "--name", NAME, "--context-hash", HASH]) == 0
    )
    assert capsys.readouterr().out == ""


def test_mark_records_the_version_the_stack_built(
    env, monkeypatch, tmp_path: Path, capsys
) -> None:
    api = FakeApi("")
    monkeypatch.setattr(resolve_ee_reuse, "_api_request", api)
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            _state(
                {"type": "datarobot:index/useCase:UseCase", "id": "u", "outputs": {}},
                _ee_resource("aaaaaaaaaaaaaaaaaaaaaaaa", OTHER_VERSION_ID),
                _ee_resource(EE_ID, VERSION_ID),
            )
        ),
        encoding="utf-8",
    )
    argv = [
        "mark",
        "--name",
        NAME,
        "--context-hash",
        HASH,
        "--pulumi-state",
        str(state_file),
    ]

    assert resolve_ee_reuse.main(argv) == 0

    patches = [call for call in api.calls if call[0] == "PATCH"]
    assert patches == [
        (
            "PATCH",
            f"{ENDPOINT}/executionEnvironments/{EE_ID}/",
            {"description": _marked()},
        )
    ]
    # DataRobot caps an environment's description at 10000 characters.
    assert len(_marked()) < 200
    assert _resolve(monkeypatch, api, capsys) == f"{EE_ID} {VERSION_ID}"


def test_mark_reads_the_state_from_stdin(env, monkeypatch) -> None:
    api = FakeApi("")
    monkeypatch.setattr(resolve_ee_reuse, "_api_request", api)
    monkeypatch.setattr(
        "sys.stdin", io.StringIO(json.dumps(_state(_ee_resource(EE_ID, VERSION_ID))))
    )

    argv = ["mark", "--name", NAME, "--context-hash", HASH, "--pulumi-state", "-"]
    assert resolve_ee_reuse.main(argv) == 0

    assert api.environment["description"] == _marked()


def test_mark_without_a_built_version_leaves_the_description(
    env, monkeypatch, tmp_path: Path
) -> None:
    api = FakeApi("previous")
    monkeypatch.setattr(resolve_ee_reuse, "_api_request", api)
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps(_state()), encoding="utf-8")
    argv = [
        "mark",
        "--name",
        NAME,
        "--context-hash",
        HASH,
        "--pulumi-state",
        str(state_file),
    ]

    assert resolve_ee_reuse.main(argv) == 0

    assert not [call for call in api.calls if call[0] == "PATCH"]


def test_mark_with_an_unreadable_state_is_not_fatal(
    env, monkeypatch, tmp_path: Path
) -> None:
    api = FakeApi("previous")
    monkeypatch.setattr(resolve_ee_reuse, "_api_request", api)
    state_file = tmp_path / "state.json"
    state_file.write_text("not json", encoding="utf-8")
    argv = [
        "mark",
        "--name",
        NAME,
        "--context-hash",
        HASH,
        "--pulumi-state",
        str(state_file),
    ]

    assert resolve_ee_reuse.main(argv) == 0
    assert api.environment["description"] == "previous"


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        pytest.param(None, NAME, id="pinned-version-reused"),
        pytest.param(
            f"CI shared EE for MCP server (context-hash={HASH})", NAME, id="legacy"
        ),
    ],
)
def test_pick_reuses_only_a_pinned_version(
    env, monkeypatch, capsys, description, expected
) -> None:
    """The name picker agrees with resolve: an old mark without a version is no match."""
    api = FakeApi(description or _marked())
    monkeypatch.setattr(pick_ee_name, "_api_request", api)

    chosen = pick_ee_name.choose_name(ENDPOINT, NAME, 30, HASH)
    log = capsys.readouterr().err

    assert chosen == expected
    if description is None:
        assert "already holds the image" in log
    else:
        assert "already holds the image" not in log
