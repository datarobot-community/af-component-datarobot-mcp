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

"""Local credential sources: command > file > key, first one set wins."""

import os
import shlex
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest

from datarobot_genai_mcp.drmcputils.token_sources import LOCAL_TOKEN_SOURCE_PRECEDENCE
from datarobot_genai_mcp.drmcputils.token_sources import EnvTokenSource
from datarobot_genai_mcp.drmcputils.token_sources import NoLocalTokenSourceError
from datarobot_genai_mcp.drmcputils.token_sources import TokenCommandSource
from datarobot_genai_mcp.drmcputils.token_sources import TokenFileSource
from datarobot_genai_mcp.drmcputils.token_sources import TokenSourceError
from datarobot_genai_mcp.drmcputils.token_sources import install_local_token_source
from datarobot_genai_mcp.drmcputils.token_sources import installed_local_token_source
from datarobot_genai_mcp.drmcputils.token_sources import local_token_source_from_env
from datarobot_genai_mcp.drmcputils.token_sources import parse_expires_at

COMMAND = "dr auth token --json"
PATH = "/run/secrets/datarobot-token"
KEY = "NjE2ZGQ5ZjE5YjNkYjQ0YzZkMGE3YmM2OmFiY2RlZg"
SECRET = "NjQ5ZGQ5ZjE5YjNkYjQ0YzZkMGE3YmM2OnNlY3JldA"


def test_precedence_is_command_then_file_then_key() -> None:
    assert LOCAL_TOKEN_SOURCE_PRECEDENCE == (
        "DATAROBOT_TOKEN_COMMAND",
        "DATAROBOT_API_TOKEN_FILE",
        "DATAROBOT_API_TOKEN",
    )


def test_command_wins_over_file_and_key() -> None:
    # GIVEN all three variables set
    environ = {
        "DATAROBOT_TOKEN_COMMAND": COMMAND,
        "DATAROBOT_API_TOKEN_FILE": PATH,
        "DATAROBOT_API_TOKEN": KEY,
    }

    # WHEN the source is chosen
    source = local_token_source_from_env(environ)

    # THEN the command is used
    assert isinstance(source, TokenCommandSource)
    assert source.command == COMMAND
    assert source.env_var == "DATAROBOT_TOKEN_COMMAND"


def test_file_wins_over_key() -> None:
    source = local_token_source_from_env(
        {"DATAROBOT_API_TOKEN_FILE": PATH, "DATAROBOT_API_TOKEN": KEY}
    )

    assert isinstance(source, TokenFileSource)
    assert source.path == PATH
    assert source.env_var == "DATAROBOT_API_TOKEN_FILE"


def test_key_alone() -> None:
    source = local_token_source_from_env({"DATAROBOT_API_TOKEN": KEY})

    assert isinstance(source, EnvTokenSource)
    assert source.get_token() == KEY
    assert source.env_var == "DATAROBOT_API_TOKEN"


def test_blank_values_count_as_unset() -> None:
    source = local_token_source_from_env(
        {
            "DATAROBOT_TOKEN_COMMAND": "  ",
            "DATAROBOT_API_TOKEN_FILE": "",
            "DATAROBOT_API_TOKEN": KEY,
        }
    )

    assert isinstance(source, EnvTokenSource)


def test_none_set_names_all_three() -> None:
    with pytest.raises(NoLocalTokenSourceError) as excinfo:
        local_token_source_from_env({})

    message = str(excinfo.value)
    for name in LOCAL_TOKEN_SOURCE_PRECEDENCE:
        assert name in message


def test_reads_the_process_environment_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in LOCAL_TOKEN_SOURCE_PRECEDENCE:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATAROBOT_API_TOKEN_FILE", PATH)

    assert isinstance(local_token_source_from_env(), TokenFileSource)


def test_repr_never_shows_a_token() -> None:
    assert KEY not in repr(EnvTokenSource(KEY))


def _command(script: str) -> str:
    """Build a token command that runs *script* with this interpreter."""
    return shlex.join([sys.executable, "-c", script])


def _printing(token: str, *, expires_in: float | None = None, counter: Path | None = None) -> str:
    lines = ["import json, time"]
    if counter is not None:
        lines.append(f"open({str(counter)!r}, 'a').write('x')")
    expires = f"time.time() + {expires_in}" if expires_in is not None else "None"
    lines.append(f"print(json.dumps({{'token': {token!r}, 'expires_at': {expires}}}))")
    return _command("; ".join(lines))


class TestTokenFileSource:
    def test_reads_the_file_and_re_reads_it_when_it_changes(self, tmp_path: Path) -> None:
        # GIVEN a token file that something else keeps fresh
        path = tmp_path / "token"
        path.write_text("first-token\n")
        source = TokenFileSource(str(path))
        assert source.get_token() == "first-token"

        # WHEN the file is rewritten
        path.write_text("second-token")
        os.utime(path, ns=(time.time_ns(), time.time_ns() + 1_000_000))

        # THEN the next call returns the new token
        assert source.get_token() == "second-token"

    def test_a_missing_file_says_which_variable(self, tmp_path: Path) -> None:
        with pytest.raises(TokenSourceError, match="DATAROBOT_API_TOKEN_FILE"):
            TokenFileSource(str(tmp_path / "missing")).get_token()

    def test_an_empty_file_is_an_error(self, tmp_path: Path) -> None:
        path = tmp_path / "token"
        path.write_text("  \n")

        with pytest.raises(TokenSourceError, match="is empty"):
            TokenFileSource(str(path)).get_token()

    def test_an_unreadable_file_is_a_friendly_error(self, tmp_path: Path) -> None:
        path = tmp_path / "token"
        path.write_text("a-token")
        path.chmod(0o000)
        try:
            with pytest.raises(TokenSourceError, match="Can't read DATAROBOT_API_TOKEN_FILE"):
                TokenFileSource(str(path)).get_token()
        finally:
            path.chmod(0o600)


class TestTokenCommandSource:
    def test_a_command_that_cannot_run_is_a_friendly_error(self, tmp_path: Path) -> None:
        # GIVEN a helper that exists but isn't executable
        helper = tmp_path / "helper"
        helper.write_text("#!/bin/sh\necho nope\n")
        helper.chmod(0o600)

        with pytest.raises(TokenSourceError, match="DATAROBOT_TOKEN_COMMAND: can't run"):
            TokenCommandSource(str(helper)).get_token()

    def test_runs_the_command_once_while_the_token_is_fresh(self, tmp_path: Path) -> None:
        counter = tmp_path / "runs"
        source = TokenCommandSource(_printing("tok-1", expires_in=3600, counter=counter))

        assert source.get_token() == "tok-1"
        assert source.get_token() == "tok-1"
        assert counter.read_text() == "x"

    def test_re_runs_the_command_before_the_token_expires(self, tmp_path: Path) -> None:
        # GIVEN a token that expires within the refresh skew
        counter = tmp_path / "runs"
        source = TokenCommandSource(
            _printing("tok", expires_in=30, counter=counter), refresh_skew_seconds=60
        )

        # WHEN it is asked for twice
        source.get_token()
        source.get_token()

        # THEN the command ran again rather than serving a token about to expire
        assert counter.read_text() == "xx"

    def test_a_token_without_expiry_is_kept(self, tmp_path: Path) -> None:
        counter = tmp_path / "runs"
        source = TokenCommandSource(_printing("tok", counter=counter))

        source.get_token()
        source.get_token()

        assert counter.read_text() == "x"

    def test_concurrent_callers_share_one_run(self, tmp_path: Path) -> None:
        # GIVEN a slow command and eight threads asking at once
        counter = tmp_path / "runs"
        script = (
            f"import json, time; open({str(counter)!r}, 'a').write('x'); time.sleep(0.3); "
            "print(json.dumps({'token': 'shared', 'expires_at': time.time() + 3600}))"
        )
        source = TokenCommandSource(_command(script))

        with ThreadPoolExecutor(max_workers=8) as pool:
            tokens = list(pool.map(lambda _: source.get_token(), range(8)))

        # THEN the command ran once and everyone got its token
        assert tokens == ["shared"] * 8
        assert counter.read_text() == "x"

    @pytest.mark.parametrize(
        ("script", "match"),
        [
            pytest.param("print('not json')", "must print JSON", id="not-json"),
            pytest.param("print('{}')", 'printed no "token"', id="no-token"),
            pytest.param(
                "import sys; sys.stderr.write('login expired\\n'); sys.exit(3)",
                "exited with status 3: login expired",
                id="non-zero-exit",
            ),
            pytest.param(
                "import json; print(json.dumps({'token': 't', 'expires_at': 'soon'}))",
                "RFC 3339 time or epoch seconds",
                id="bad-expiry",
            ),
        ],
    )
    def test_failures_say_what_went_wrong(self, script: str, match: str) -> None:
        with pytest.raises(TokenSourceError, match=match):
            TokenCommandSource(_command(script)).get_token()

    def test_a_missing_program_is_named(self) -> None:
        with pytest.raises(TokenSourceError, match="'no-such-dr-token-helper' was not found"):
            TokenCommandSource("no-such-dr-token-helper --json").get_token()

    def test_a_hung_command_times_out(self) -> None:
        source = TokenCommandSource(_command("import time; time.sleep(5)"), timeout_seconds=0.2)

        with pytest.raises(TokenSourceError, match="did not finish within 0.2s"):
            source.get_token()

    def test_errors_never_carry_the_token(self) -> None:
        script = f"import sys; sys.stderr.write('token={SECRET} rejected\\n'); sys.exit(1)"

        with pytest.raises(TokenSourceError) as excinfo:
            TokenCommandSource(_command(script)).get_token()

        assert SECRET not in str(excinfo.value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (1_800_000_000, 1_800_000_000.0),
        ("2027-01-15T10:00:00Z", datetime(2027, 1, 15, 10, tzinfo=UTC).timestamp()),
        ("2027-01-15T11:00:00+01:00", datetime(2027, 1, 15, 10, tzinfo=UTC).timestamp()),
    ],
)
def test_parse_expires_at(value: object, expected: float | None) -> None:
    assert parse_expires_at(value) == expected


@pytest.mark.parametrize("value", ["2027-01-15T10:00:00", "tomorrow", True, [1]])
def test_parse_expires_at_rejects(value: object) -> None:
    with pytest.raises(TokenSourceError):
        parse_expires_at(value)


class TestInstalledSource:
    @pytest.fixture(autouse=True)
    def _uninstall(self) -> Iterator[None]:
        yield
        install_local_token_source(None)

    def test_none_is_installed_by_default(self) -> None:
        assert installed_local_token_source() is None

    def test_install_and_remove(self) -> None:
        source = EnvTokenSource(KEY)

        install_local_token_source(source)
        assert installed_local_token_source() is source

        install_local_token_source(None)
        assert installed_local_token_source() is None
