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

"""app/main.py: the error handling around server start, and how it builds the server."""

import errno
import os
import runpy
import socket
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import datarobot_genai_mcp.drmcp as drmcp
import pytest
import requests
from datarobot.errors import ClientError

import app.core.user_config as user_config
import app.core.user_credentials as user_credentials
import app.main as main_module
from app.core.server_lifecycle import ServerLifecycle
from app.core.user_config import get_user_config
from app.core.user_credentials import get_user_credentials
from app.main import (
    _format_port_in_use_message,
    handle_asyncio_exception,
    suppress_keyboard_interrupt_traceback,
)

MAIN_PATH = Path(main_module.__file__)
APP_DIR = MAIN_PATH.parent


def test_port_message_names_the_port_and_the_next_one() -> None:
    message = _format_port_in_use_message(8080)

    assert "Port 8080 is already in use" in message
    assert "lsof -i :8080" in message
    assert "export MCP_SERVER_PORT=8081" in message


def test_keyboard_interrupt_exits_cleanly() -> None:
    with pytest.raises(SystemExit) as exc:
        suppress_keyboard_interrupt_traceback(
            KeyboardInterrupt, KeyboardInterrupt(), None
        )
    assert exc.value.code == 0


def test_other_exceptions_go_to_the_default_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = MagicMock()
    monkeypatch.setattr(sys, "__excepthook__", hook)
    error = ValueError("boom")

    suppress_keyboard_interrupt_traceback(ValueError, error, None)

    hook.assert_called_once_with(ValueError, error, None)


def test_asyncio_keyboard_interrupt_is_swallowed() -> None:
    loop = MagicMock()

    handle_asyncio_exception(loop, {"exception": KeyboardInterrupt()})

    loop.default_exception_handler.assert_not_called()


def test_asyncio_port_in_use_exits_with_the_port_message(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(main_module, "_get_server_port", lambda: 9123)

    with pytest.raises(SystemExit) as exc:
        handle_asyncio_exception(
            MagicMock(), {"exception": OSError(errno.EADDRINUSE, "in use")}
        )

    assert exc.value.code == 1
    assert "Port 9123 is already in use" in caplog.text


def test_other_asyncio_errors_reach_the_default_handler() -> None:
    loop = MagicMock()
    context = {"exception": RuntimeError("boom")}

    handle_asyncio_exception(loop, context)

    loop.default_exception_handler.assert_called_once_with(context)


def test_user_config_and_credentials_are_singletons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(user_config, "_user_config", None)
    monkeypatch.setattr(user_credentials, "_user_credentials", None)
    monkeypatch.setenv("USER_NAME", "alice")

    assert get_user_config().user_name == "alice"
    assert get_user_config() is get_user_config()
    assert get_user_credentials() is get_user_credentials()


# --- running app/main.py as the server entry point --------------------------


@pytest.fixture
def run_main(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Run app/main.py as __main__ with create_mcp_server and the port check faked.

    Yields a function that takes what server.run() should do and returns the fake
    create_mcp_server, so a test can check how the server was built.
    """
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    config = MagicMock(mcp_server_port=0)
    monkeypatch.setattr(drmcp, "get_config", lambda: config)

    def _run(run_effect: BaseException | None = None) -> MagicMock:
        server = MagicMock()
        if run_effect is not None:
            server.run.side_effect = run_effect
        create = MagicMock(return_value=server)
        monkeypatch.setattr(drmcp, "create_mcp_server", create)
        runpy.run_path(str(MAIN_PATH), run_name="__main__")
        return create

    yield _run


def test_main_builds_the_server_with_the_user_extensions(run_main: Any) -> None:
    create = run_main()

    kwargs = create.call_args.kwargs
    assert kwargs["transport"] == "streamable-http"
    assert kwargs["load_native_mcp_tools"] is True
    assert kwargs["config_factory"].__name__ == "get_user_config"
    assert kwargs["credentials_factory"].__name__ == "get_user_credentials"
    assert isinstance(kwargs["lifecycle"], ServerLifecycle)
    assert kwargs["additional_module_paths"] == [
        (os.path.join(APP_DIR, "tools"), "app.tools"),
        (os.path.join(APP_DIR, "prompts"), "app.prompts"),
        (os.path.join(APP_DIR, "resources"), "app.resources"),
        (os.path.join(APP_DIR, "routes"), "app.routes"),
    ]
    # The handler goes to the loop the server serves on. Its name is compared: running
    # main.py as a script gives it its own copy of the function.
    run_kwargs = create.return_value.run.call_args.kwargs
    actual = (run_kwargs["show_banner"], run_kwargs["loop_exception_handler"].__name__)
    expected = (True, handle_asyncio_exception.__name__)
    assert actual == expected
    assert sys.excepthook.__name__ == "suppress_keyboard_interrupt_traceback"


@pytest.mark.parametrize(
    ("run_effect", "exit_code", "message"),
    [
        (requests.exceptions.ConnectionError(), 1, "Could not reach DataRobot"),
        (OSError(errno.EADDRINUSE, "in use"), 1, "is already in use"),
        (ClientError("unauthorized", 401), 1, "authentication failed"),
        (KeyboardInterrupt(), 0, ""),
    ],
)
def test_main_turns_known_start_errors_into_a_clean_exit(
    run_main: Any,
    caplog: pytest.LogCaptureFixture,
    run_effect: BaseException,
    exit_code: int,
    message: str,
) -> None:
    with pytest.raises(SystemExit) as exc:
        run_main(run_effect)

    assert exc.value.code == exit_code
    assert message in caplog.text


@pytest.mark.parametrize(
    "run_effect",
    [OSError(errno.EACCES, "denied"), ClientError("server error", 500)],
)
def test_main_reraises_unknown_start_errors(
    run_main: Any, run_effect: BaseException
) -> None:
    with pytest.raises(type(run_effect)):
        run_main(run_effect)


def test_main_stops_before_building_when_the_port_is_taken(
    run_main: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("0.0.0.0", 0))
        listener.listen()
        port = listener.getsockname()[1]
        monkeypatch.setattr(
            drmcp, "get_config", lambda: MagicMock(mcp_server_port=port)
        )

        with pytest.raises(SystemExit) as exc:
            create = MagicMock()
            monkeypatch.setattr(drmcp, "create_mcp_server", create)
            runpy.run_path(str(MAIN_PATH), run_name="__main__")

    assert exc.value.code == 1
    create.assert_not_called()
