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
"""Validation and failure paths of the batch prediction tools."""

from typing import Any
from unittest.mock import MagicMock
from unittest.mock import patch

import datarobot as dr
import pytest
from datarobot.errors import ClientError

from datarobot_genai_mcp.drmcputils.exceptions import ToolError
from datarobot_genai_mcp.drmcputils.exceptions import ToolErrorKind
from datarobot_genai_mcp.drtools.predictive import predict

pytestmark = pytest.mark.usefixtures("mock_get_client_context_with_token_from_request_header")

DL = "https://app.example/api/v2/batchPredictions/j1/download/"


def test_download_url_is_none_when_status_fails() -> None:
    job = MagicMock()
    job.get_status.side_effect = RuntimeError("boom")
    assert predict._batch_job_download_url(job) is None


def test_tool_error_without_url_has_plain_message() -> None:
    err = predict._tool_error_with_batch_url("nope", None)
    assert err.kind == ToolErrorKind.UPSTREAM
    assert "url:" not in str(err)
    assert "nope" in str(err)


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"deployment_id": " ", "dataset_id": "ds"}, "deployment_id"),
        ({"deployment_id": "dep", "dataset_id": ""}, "dataset_id"),
    ],
)
async def test_batch_from_dataset_validates_ids(kwargs: dict[str, str], field: str) -> None:
    with pytest.raises(ToolError, match=f"'{field}' cannot be empty") as exc:
        await predict.predict_batch_predictions_from_dataset(**kwargs)
    assert exc.value.kind == ToolErrorKind.VALIDATION


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"deployment_id": "", "project_id": "p"}, "deployment_id"),
        ({"deployment_id": "dep", "project_id": "  "}, "project_id"),
        ({"deployment_id": "dep", "project_id": "p", "dataset_id": " "}, "dataset_id"),
        ({"deployment_id": "dep", "project_id": "p", "partition": ""}, "partition"),
    ],
)
async def test_batch_from_partition_validates_args(kwargs: dict[str, Any], field: str) -> None:
    with pytest.raises(ToolError, match=f"'{field}' cannot be empty") as exc:
        await predict.predict_batch_predictions_from_partition(**kwargs)
    assert exc.value.kind == ToolErrorKind.VALIDATION


async def test_batch_from_dataset_maps_client_error() -> None:
    with (
        patch.object(dr.Dataset, "get", side_effect=ClientError("no dataset", 404)),
        patch.object(dr.BatchPredictionJob, "score") as score,
    ):
        with pytest.raises(ToolError, match=r"DataRobot API error \(404\)") as exc:
            await predict.predict_batch_predictions_from_dataset(deployment_id="d", dataset_id="x")
    assert exc.value.kind == ToolErrorKind.NOT_FOUND
    score.assert_not_called()


async def test_batch_from_partition_maps_client_error() -> None:
    with patch.object(dr.BatchPredictionJob, "score", side_effect=ClientError("forbidden", 403)):
        with pytest.raises(ToolError, match=r"DataRobot API error \(403\)") as exc:
            await predict.predict_batch_predictions_from_partition(
                deployment_id="d", project_id="p", dataset_id="ds", partition="holdout"
            )
    assert exc.value.kind == ToolErrorKind.UPSTREAM


async def test_batch_from_partition_sends_dataset_id() -> None:
    job = MagicMock(id="j1")
    job.get_status.return_value = {"status": "INITIALIZING", "links": {}, "job_spec": {}}
    with patch.object(dr.BatchPredictionJob, "score", return_value=job) as score:
        result = await predict.predict_batch_predictions_from_partition(
            deployment_id="d", project_id="p", dataset_id="ds"
        )
    assert score.call_args.kwargs["intake_settings"] == {
        "type": "dss",
        "project_id": "p",
        "dataset_id": "ds",
    }
    assert result["batch_job_status"] == "INITIALIZING"


@pytest.mark.parametrize(
    "tool", [predict.predict_get_batch_job_status, predict.predict_get_batch_results]
)
async def test_job_lookup_maps_client_error(tool: Any) -> None:
    with patch.object(dr.BatchPredictionJob, "get", side_effect=ClientError("gone", 404)) as get:
        with pytest.raises(ToolError) as exc:
            await tool(job_id=" j1 ")
    get.assert_called_once_with("j1")
    assert exc.value.kind == ToolErrorKind.NOT_FOUND


def _job_with_url() -> MagicMock:
    job = MagicMock(id="j1")
    job.get_status.return_value = {"links": {"download": DL}}
    return job


async def test_results_wraps_unexpected_download_error() -> None:
    job = _job_with_url()
    job.download.side_effect = ConnectionError("reset by peer")
    with patch.object(dr.BatchPredictionJob, "get", return_value=job):
        with pytest.raises(ToolError, match="Failed to download batch prediction results") as exc:
            await predict.predict_get_batch_results(job_id="j1", download_timeout=5)
    assert DL in str(exc.value)
    assert isinstance(exc.value.__cause__, ConnectionError)
    assert job.download.call_args.kwargs == {"timeout": 5, "read_timeout": 660}


async def test_results_rejects_non_utf8_csv() -> None:
    job = _job_with_url()
    job.download.side_effect = lambda buf, **_: buf.write(b"\xff\xfe\xfa")
    with patch.object(dr.BatchPredictionJob, "get", return_value=job):
        with pytest.raises(ToolError, match="not valid UTF-8") as exc:
            await predict.predict_get_batch_results(job_id="j1")
    assert DL in str(exc.value)
