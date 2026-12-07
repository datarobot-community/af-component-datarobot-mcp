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

"""The shared use case, build-dir naming, EE lookup by name and provider output."""

import importlib
import importlib.util
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, Mock

import datarobot
import datarobot_pulumi_utils.pulumi
import pulumi
import pulumi_datarobot
import pytest

import infra

# The app name from this test's folder (<app>_infra), so the test holds for any app name.
APP_NAME = Path(__file__).resolve().parent.name.removesuffix("_infra")
mcp_bundle = importlib.import_module(f"infra.{APP_NAME}_infra.mcp_bundle")
mcp_ee = importlib.import_module(f"infra.{APP_NAME}_infra.mcp_execution_environment")
mcp_utils = importlib.import_module(f"infra.{APP_NAME}_infra.mcp_utils")


class TestUseCase:
    @pytest.fixture
    def stubs(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, MagicMock]:
        stubs = {
            "use_case_cls": MagicMock(),
            "export": MagicMock(),
            "output": MagicMock(),
        }
        monkeypatch.setattr(pulumi_datarobot, "UseCase", stubs["use_case_cls"])
        monkeypatch.setattr(datarobot_pulumi_utils.pulumi, "export", stubs["export"])
        monkeypatch.setattr(pulumi, "Output", stubs["output"])
        monkeypatch.setattr(pulumi, "info", MagicMock())
        monkeypatch.delenv("DATAROBOT_DEFAULT_USE_CASE", raising=False)
        monkeypatch.delenv("DATAROBOT_ENDPOINT", raising=False)
        return stubs

    @staticmethod
    def load_fresh() -> ModuleType:
        """Run the package's top-level code again as a separate module."""
        spec = importlib.util.spec_from_file_location(
            "_fresh_infra_package", infra.__file__
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_creates_a_use_case_by_default(self, stubs: dict[str, MagicMock]) -> None:
        module = self.load_fresh()

        stubs["use_case_cls"].assert_called_once()
        stubs["use_case_cls"].get.assert_not_called()
        assert module.use_case is stubs["use_case_cls"].return_value

    def test_reuses_an_existing_use_case(
        self, monkeypatch: pytest.MonkeyPatch, stubs: dict[str, MagicMock]
    ) -> None:
        monkeypatch.setenv("DATAROBOT_DEFAULT_USE_CASE", "uc-123")

        module = self.load_fresh()

        stubs["use_case_cls"].get.assert_called_once()
        assert stubs["use_case_cls"].get.call_args.kwargs["id"] == "uc-123"
        stubs["use_case_cls"].assert_not_called()
        assert module.use_case is stubs["use_case_cls"].get.return_value

    def test_otel_endpoint_drops_the_api_suffix(
        self, monkeypatch: pytest.MonkeyPatch, stubs: dict[str, MagicMock]
    ) -> None:
        monkeypatch.setenv("DATAROBOT_ENDPOINT", "https://app.example.com/api/v2/")

        self.load_fresh()

        stubs["export"].assert_any_call(
            "OTEL_EXPORTER_OTLP_ENDPOINT", "https://app.example.com/otel"
        )


class TestWorkloadBuildDir:
    def test_unsafe_characters_in_the_asset_name_become_dashes(
        self, tmp_path: Path
    ) -> None:
        bundler = mcp_bundle.FileBundler(
            deployment_app_abs_path=tmp_path / "app", project_dir_abs_path=tmp_path
        )

        actual = bundler.get_workload_build_dir_abs_path(
            ".build", "[my stack] [app_1.x]"
        )

        assert actual == tmp_path / ".build" / "-my-stack---app_1.x-"


class TestFindExecutionEnvironmentIdByName:
    def test_none_when_no_exact_match(self, monkeypatch: pytest.MonkeyPatch) -> None:
        near_miss = Mock(id="ee-1")
        near_miss.name = "shared-ee-copy"
        listing = MagicMock(return_value=[near_miss])
        monkeypatch.setattr(datarobot.ExecutionEnvironment, "list", listing)

        actual = mcp_ee._find_execution_environment_id_by_name("shared-ee")

        assert actual is None
        listing.assert_called_once_with(search_for="shared-ee")

    def test_newest_wins_among_duplicates_with_a_warning(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        environments = []
        for env_id, created in (
            ("ee-old", "2026-01-01T00:00:00Z"),
            ("ee-new", "2026-06-01T00:00:00Z"),
            ("ee-undated", None),
        ):
            environment = Mock(id=env_id, created=created)
            environment.name = "shared-ee"
            environments.append(environment)
        monkeypatch.setattr(
            datarobot.ExecutionEnvironment, "list", MagicMock(return_value=environments)
        )
        warn = MagicMock()
        monkeypatch.setattr(pulumi, "warn", warn)

        actual = mcp_ee._find_execution_environment_id_by_name("shared-ee")

        assert actual == "ee-new"
        warn.assert_called_once()
        assert "Found 3 execution environments" in warn.call_args.args[0]


class TestInfraProviderOutput:
    def test_to_dict_exposes_every_field_the_stack_reads(self) -> None:
        output = mcp_utils.InfraProviderOutput(
            execution_environment=None,
            deployment=None,
            mcp_server_mcp_endpoint="https://example.com/mcp",
            mcp_server_base_endpoint="https://example.com/",
            mcp_custom_model_runtime_parameters=[],
        )

        assert output.to_dict() == {
            "execution_environment": None,
            "deployment": None,
            "mcp_server_mcp_endpoint": "https://example.com/mcp",
            "mcp_server_base_endpoint": "https://example.com/",
            "mcp_custom_model_runtime_parameters": [],
        }
