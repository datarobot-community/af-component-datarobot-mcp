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
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import datarobot as dr
import pytest

from datarobot_genai_mcp.drtools.core import deployment_utils
from datarobot_genai_mcp.drtools.core.deployment_utils import _select_execution_environment
from datarobot_genai_mcp.drtools.core.deployment_utils import _target_type_from_string
from datarobot_genai_mcp.drtools.core.deployment_utils import deploy_custom_model_impl
from datarobot_genai_mcp.drtools.core.deployment_utils import find_model_file_in_folder


def _env(env_id: str, name: str, version_id: str | None = "v1") -> SimpleNamespace:
    latest = SimpleNamespace(id=version_id) if version_id else None
    return SimpleNamespace(id=env_id, name=name, latest_successful_version=latest)


def _client_with_envs(*envs: SimpleNamespace) -> MagicMock:
    client = MagicMock()
    client.ExecutionEnvironment.list.return_value = list(envs)
    return client


# --- find_model_file_in_folder ------------------------------------------------


def test_find_model_file_matches_known_extensions(tmp_path: Path) -> None:
    (tmp_path / "custom.py").write_text("")
    (tmp_path / "MODEL.JOBLIB").write_text("")
    assert find_model_file_in_folder(str(tmp_path)) == str(tmp_path / "MODEL.JOBLIB")


def test_find_model_file_returns_none_without_model(tmp_path: Path) -> None:
    (tmp_path / "custom.py").write_text("")
    (tmp_path / "requirements.txt").write_text("")
    assert find_model_file_in_folder(str(tmp_path)) is None


# --- _target_type_from_string -------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Binary", dr.TARGET_TYPE.BINARY),
        ("REGRESSION", dr.TARGET_TYPE.REGRESSION),
        ("multiclass", dr.TARGET_TYPE.MULTICLASS),
        ("TextGeneration", "TextGeneration"),
    ],
)
def test_target_type_from_string(value: str, expected: str) -> None:
    assert _target_type_from_string(value) == expected


# --- _select_execution_environment -------------------------------------------


def test_select_env_by_explicit_id() -> None:
    wanted = _env("e2", "anything", "ver2")
    client = _client_with_envs(_env("e1", "other"), wanted)
    assert _select_execution_environment(client, "e2") == (wanted, "ver2")


def test_select_env_by_id_without_successful_version() -> None:
    client = _client_with_envs(_env("e1", "x", None))
    with pytest.raises(ValueError, match="has no successful version"):
        _select_execution_environment(client, "e1")


def test_select_env_by_id_not_found() -> None:
    client = _client_with_envs(_env("e1", "x"))
    with pytest.raises(ValueError, match="Execution environment not found: nope"):
        _select_execution_environment(client, "nope")


def test_select_env_prefers_last_scikit_311_dropin() -> None:
    first = _env("s1", "[DataRobot] Python 3.11 Scikit-Learn Drop-In", "a")
    last = _env("s2", "[DataRobot] Python 3.11 Scikit-Learn Drop-In v2", "b")
    other = _env("p1", "[DataRobot] Python 3.12 Prediction", "c")
    client = _client_with_envs(first, other, last)
    assert _select_execution_environment(client, None) == (last, "b")


def test_select_env_falls_back_to_python_311_or_312() -> None:
    old = _env("p0", "[DataRobot] Python 3.9 Drop-In", "z")
    good = _env("p1", "[DataRobot] Python 3.12 Prediction", "c")
    client = _client_with_envs(good, old, _env("r", "[DataRobot] R Drop-In"))
    assert _select_execution_environment(client, None) == (good, "c")


def test_select_env_falls_back_to_any_python_prediction_env() -> None:
    old = _env("p0", "[DataRobot] Python 3.9 Drop-In", "z")
    client = _client_with_envs(_env("r", "[DataRobot] R Drop-In"), old)
    assert _select_execution_environment(client, None) == (old, "z")


def test_select_env_raises_when_no_python_env() -> None:
    client = _client_with_envs(_env("r", "[DataRobot] R Drop-In"), _env("j", "Java"))
    with pytest.raises(ValueError, match="No suitable Python execution environment"):
        _select_execution_environment(client, None)


def test_select_env_auto_choice_without_successful_version() -> None:
    env = _env("s1", "[DataRobot] Python 3.11 Scikit-Learn Drop-In", None)
    client = _client_with_envs(env)
    with pytest.raises(ValueError, match=r"\(s1\) has no successful version"):
        _select_execution_environment(client, None)


# --- deploy_custom_model_impl -------------------------------------------------


@pytest.fixture
def model_folder(tmp_path: Path) -> Path:
    (tmp_path / "custom.py").write_text("def score(): ...\n")
    (tmp_path / "requirements.txt").write_text("scikit-learn\n")
    (tmp_path / "model.pkl").write_bytes(b"\x80")
    return tmp_path


def _deploy_client(build_status: str = "success", build_returns_none: bool = False) -> MagicMock:
    client = _client_with_envs(_env("env1", "[DataRobot] Python 3.11 Scikit-Learn Drop-In", "ev1"))
    client.PredictionServer.list.return_value = [
        SimpleNamespace(id="ps1"),
        SimpleNamespace(id="ps2"),
    ]
    client.CustomInferenceModel.create.return_value = SimpleNamespace(id="cm1")
    client.CustomModelVersion.create_clean.return_value = SimpleNamespace(id="cmv1")
    build = MagicMock(build_status=build_status)
    build.get_log.return_value = "pip exploded"
    if build_returns_none:
        client.CustomModelVersionDependencyBuild.start_build.return_value = None
        client.CustomModelVersionDependencyBuild.get_build_info.return_value = build
    else:
        client.CustomModelVersionDependencyBuild.start_build.return_value = build
    client.RegisteredModelVersion.create_for_custom_model_version.return_value = SimpleNamespace(
        id="rmv1"
    )
    client.Deployment.create_from_registered_model_version.return_value = SimpleNamespace(
        id="dep1", label="My label"
    )
    return client


def test_deploy_custom_model_happy_path(model_folder: Path) -> None:
    client = _deploy_client()
    result = deploy_custom_model_impl(
        client,
        str(model_folder),
        str(model_folder / "model.pkl"),
        name="churn",
        target_type="Binary",
        target_name="is_churn",
        positive_class_label="yes",
        negative_class_label="no",
        deployment_label="My label",
        description="desc",
    )
    assert result == {
        "deployment_id": "dep1",
        "label": "My label",
        "custom_model_id": "cm1",
        "custom_model_version_id": "cmv1",
        "registered_model_version_id": "rmv1",
    }
    client.CustomInferenceModel.create.assert_called_once_with(
        name="churn",
        target_type=dr.TARGET_TYPE.BINARY,
        target_name="is_churn",
        description="desc",
        language="python",
        positive_class_label="yes",
        negative_class_label="no",
    )
    clean_kwargs = client.CustomModelVersion.create_clean.call_args.kwargs
    assert clean_kwargs["base_environment_id"] == "env1"
    assert clean_kwargs["base_environment_version_id"] == "ev1"
    assert [name for _, name in clean_kwargs["files"]] == [
        "custom.py",
        "requirements.txt",
        "model.pkl",
    ]
    client.RegisteredModelVersion.create_for_custom_model_version.assert_called_once_with(
        custom_model_version_id="cmv1",
        registered_model_name="churn (cm1)",
        description="desc",
    )
    deploy_kwargs = client.Deployment.create_from_registered_model_version.call_args.kwargs
    assert deploy_kwargs["default_prediction_server_id"] == "ps1"
    assert deploy_kwargs["label"] == "My label"
    client.CustomModelVersionDependencyBuild.get_build_info.assert_not_called()


def test_deploy_custom_model_multiclass_defaults(model_folder: Path) -> None:
    client = _deploy_client(build_returns_none=True)
    deploy_custom_model_impl(
        client,
        str(model_folder),
        str(model_folder / "model.pkl"),
        name="iris",
        target_type="multiclass",
        target_name="species",
        class_labels=["a", "b", "c"],
    )
    create_kwargs = client.CustomInferenceModel.create.call_args.kwargs
    assert create_kwargs["class_labels"] == ["a", "b", "c"]
    assert create_kwargs["description"] == ""
    assert "positive_class_label" not in create_kwargs
    client.CustomModelVersionDependencyBuild.get_build_info.assert_called_once_with(
        custom_model_id="cm1", custom_model_version_id="cmv1"
    )
    rmv_kwargs = client.RegisteredModelVersion.create_for_custom_model_version.call_args.kwargs
    assert rmv_kwargs["description"] == "iris"
    deploy_kwargs = client.Deployment.create_from_registered_model_version.call_args.kwargs
    assert deploy_kwargs["label"] == "iris"


@pytest.mark.parametrize("missing", ["custom.py", "requirements.txt"])
def test_deploy_custom_model_requires_files(model_folder: Path, missing: str) -> None:
    (model_folder / missing).unlink()
    with pytest.raises(FileNotFoundError, match=missing):
        deploy_custom_model_impl(
            MagicMock(), str(model_folder), str(model_folder / "model.pkl"), "n", "binary", "t"
        )


def test_deploy_custom_model_requires_model_file(model_folder: Path) -> None:
    with pytest.raises(FileNotFoundError, match="Model file not found"):
        deploy_custom_model_impl(
            MagicMock(), str(model_folder), str(model_folder / "nope.pkl"), "n", "binary", "t"
        )


def test_deploy_custom_model_requires_prediction_server(model_folder: Path) -> None:
    client = _deploy_client()
    client.PredictionServer.list.return_value = []
    with pytest.raises(ValueError, match="No prediction servers"):
        deploy_custom_model_impl(
            client, str(model_folder), str(model_folder / "model.pkl"), "n", "binary", "t"
        )
    client.CustomInferenceModel.create.assert_not_called()


def test_deploy_custom_model_failed_build_raises_with_log(model_folder: Path) -> None:
    client = _deploy_client(build_status="failed")
    with pytest.raises(RuntimeError, match="Dependency build failed: pip exploded"):
        deploy_custom_model_impl(
            client, str(model_folder), str(model_folder / "model.pkl"), "n", "binary", "t"
        )
    client.Deployment.create_from_registered_model_version.assert_not_called()


def test_module_constants() -> None:
    assert ".pkl" in deployment_utils.MODEL_EXTENSIONS
    assert deployment_utils.REQUIRED_FILES == ("custom.py", "requirements.txt")
