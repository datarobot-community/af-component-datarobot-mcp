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
"""The orphan sweep deletes only this repository's own e2e leftovers, and only old ones."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import cleanup_orphan_stacks
import pytest

ENDPOINT = "https://dr.example/api/v2"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
OLD = "2026-12-08T09:30:00.123456Z"  # two days before NOW
YOUNG = "2026-12-10T10:00:00Z"  # two hours before NOW
OWN = "[ci-e2e-afmcp-serverless-docker-48141340838]"
# The recipe deploys with the same account and its own ci-e2e-recipe- names.
OTHER_REPO = "[ci-e2e-recipe-serverless-docker-48141340838]"
# Runs from before the afmcp prefix carried no repository name: never matched.
UNPREFIXED = "[ci-e2e-serverless-docker-48141340838]"

LISTINGS = {
    "deployments": [
        {"id": "d-old", "label": f"{OWN} [mcp] Deployment", "createdAt": OLD},
        {"id": "d-young", "label": f"{OWN} [mcp] Deployment", "createdAt": YOUNG},
        {"id": "d-other", "label": f"{OTHER_REPO} [mcp] Deployment", "createdAt": OLD},
        {
            "id": "d-unprefixed",
            "label": f"{UNPREFIXED} [mcp] Deployment",
            "createdAt": OLD,
        },
        {"id": "d-user", "label": "My MCP server", "createdAt": OLD},
    ],
    "registeredModels": [
        {"id": "r-old", "name": f"{OWN} [mcp] Registered Model", "createdAt": OLD},
    ],
    "customModels": [
        {"id": "c-old", "name": f"{OWN} [mcp] Custom Model", "created": OLD},
        {"id": "c-other", "name": f"{OTHER_REPO} [mcp] Custom Model", "created": OLD},
        {"id": "c-no-age", "name": f"{OWN} [mcp] Custom Model"},
    ],
    "predictionEnvironments": [
        {"id": "p-old", "name": f"{OWN} PE", "importMeta": {"dateCreated": OLD}},
        {"id": "p-no-age", "name": f"{OWN} PE"},
    ],
    "useCases": [
        {"id": "u-old", "name": f"DataRobot MCP Server {OWN}", "createdAt": OLD},
        {
            "id": "u-other",
            "name": "DataRobot MCP Server [infra]",
            "description": "CI E2E deployment test for DataRobot MCP Server.",
            "createdAt": OLD,
        },
    ],
}
OLD_OWN_IDS = ["d-old", "r-old", "c-old", "p-old", "u-old"]


@pytest.fixture
def deleted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake_list_all(endpoint: str, route: str) -> list[dict]:
        assert endpoint == ENDPOINT
        return LISTINGS[route]

    def fake_request(method: str, url: str) -> tuple[int, dict]:
        assert method == "DELETE", url
        calls.append(url.rstrip("/").rsplit("/", 1)[-1])
        return 204, {}

    monkeypatch.setattr(cleanup_orphan_stacks, "_list_all", fake_list_all)
    monkeypatch.setattr(cleanup_orphan_stacks, "_request", fake_request)
    return calls


def _sweep(delete: bool, min_age_hours: float = 24) -> int:
    return cleanup_orphan_stacks.sweep(
        ENDPOINT, delete=delete, min_age=timedelta(hours=min_age_hours), now=NOW
    )


def test_delete_removes_only_old_resources_of_this_repository(deleted, capsys) -> None:
    assert _sweep(delete=True) == 0

    assert deleted == OLD_OWN_IDS  # in dependency order
    out = capsys.readouterr().out
    assert "kept d-young" in out
    assert "kept c-no-age" in out


def test_dry_run_deletes_nothing(deleted, capsys) -> None:
    assert _sweep(delete=False) == 0

    assert deleted == []
    out = capsys.readouterr().out
    for resource_id in OLD_OWN_IDS:
        assert f"would delete {resource_id}" in out
    assert "d-other" not in out
    assert "d-unprefixed" not in out
    assert "u-other" not in out


def test_age_is_configurable(deleted) -> None:
    _sweep(delete=True, min_age_hours=1)

    assert "d-young" in deleted
    assert "d-other" not in deleted


def test_main_is_a_dry_run_with_a_24_hour_default(deleted, monkeypatch) -> None:
    monkeypatch.setenv("DATAROBOT_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("DATAROBOT_API_TOKEN", "test-token")
    seen: dict = {}

    def fake_sweep(
        endpoint: str, *, delete: bool, min_age: timedelta, now: datetime
    ) -> int:
        seen.update(endpoint=endpoint, delete=delete, min_age=min_age)
        return 0

    monkeypatch.setattr(cleanup_orphan_stacks, "sweep", fake_sweep)

    assert cleanup_orphan_stacks.main([]) == 0
    assert seen == {
        "endpoint": ENDPOINT,
        "delete": False,
        "min_age": timedelta(hours=24),
    }

    assert cleanup_orphan_stacks.main(["--delete", "--min-age-hours", "6"]) == 0
    assert seen["delete"] is True
    assert seen["min_age"] == timedelta(hours=6)


def test_negative_age_is_refused(monkeypatch) -> None:
    monkeypatch.setenv("DATAROBOT_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("DATAROBOT_API_TOKEN", "test-token")

    with pytest.raises(SystemExit):
        cleanup_orphan_stacks.main(["--min-age-hours", "-1"])
