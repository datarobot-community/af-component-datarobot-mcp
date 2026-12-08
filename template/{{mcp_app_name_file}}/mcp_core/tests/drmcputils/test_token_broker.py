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

"""The token broker types, refusals, principal context and connect_token."""

import asyncio
import dataclasses
import inspect
from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from datarobot_genai_mcp.drmcputils.token_broker import BrokerUnavailableError
from datarobot_genai_mcp.drmcputils.token_broker import ConsentRequiredError
from datarobot_genai_mcp.drmcputils.token_broker import MintedToken
from datarobot_genai_mcp.drmcputils.token_broker import NotGrantedError
from datarobot_genai_mcp.drmcputils.token_broker import Principal
from datarobot_genai_mcp.drmcputils.token_broker import TokenBroker
from datarobot_genai_mcp.drmcputils.token_broker import TokenBrokerError
from datarobot_genai_mcp.drmcputils.token_broker import TokenTarget
from datarobot_genai_mcp.drmcputils.token_broker import connect_token
from datarobot_genai_mcp.drmcputils.token_broker import current_principal
from datarobot_genai_mcp.drmcputils.token_broker import install_token_broker
from datarobot_genai_mcp.drmcputils.token_broker import installed_token_broker
from datarobot_genai_mcp.drmcputils.token_broker import use_principal

SUBJECT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.c2lnbmF0dXJl"
NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC)


def principal(user: str = "u-1", subject: str | None = SUBJECT) -> Principal:
    return Principal(
        tenant_id="t-1",
        org_id="o-1",
        user_id=user,
        subject_token=subject,
        source="external_jwt" if subject else "api_key",
    )


class RecordingBroker:
    """Mints ``token-<n>`` and records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[Principal, TokenTarget]] = []

    async def get_token(self, principal: Principal, target: TokenTarget) -> MintedToken:
        self.calls.append((principal, target))
        return MintedToken(f"token-{len(self.calls)}", NOW + timedelta(minutes=5))


@pytest.fixture(autouse=True)
def no_installed_broker() -> Iterator[None]:
    install_token_broker(None)
    yield
    install_token_broker(None)


class TestPrincipal:
    def test_fields_are_the_contract(self) -> None:
        names = [f.name for f in dataclasses.fields(Principal)]
        assert names == ["tenant_id", "org_id", "user_id", "subject_token", "source"]

    def test_repr_hides_the_subject_token(self) -> None:
        assert SUBJECT not in repr(principal())

    @pytest.mark.parametrize("tenant,user", [("", "u"), ("t", "")])
    def test_needs_tenant_and_user(self, tenant: str, user: str) -> None:
        with pytest.raises(ValueError):
            Principal(
                tenant_id=tenant, org_id=None, user_id=user, subject_token=None, source="api_key"
            )

    def test_frozen(self) -> None:
        with pytest.raises(AttributeError):
            principal().user_id = "other"  # type: ignore[misc]


class TestTokenTarget:
    def test_provider_target_uses_the_connect_broker_resource_name(self) -> None:
        target = TokenTarget.for_provider("jira", scopes=["write:jira-work", "read:jira-work"])
        assert target.kind == "provider"
        assert target.audience == "urn:datarobot:provider:jira"
        assert target.scopes == ("read:jira-work", "write:jira-work")

    def test_equal_scopes_compare_equal(self) -> None:
        a = TokenTarget.for_provider("jira", scopes=["b", "a", "a"])
        b = TokenTarget.for_provider("jira", scopes=["a", "b"])
        assert a == b
        assert hash(a) == hash(b)

    def test_needs_an_audience(self) -> None:
        with pytest.raises(ValueError):
            TokenTarget(kind="mcp_server", audience="")
        with pytest.raises(ValueError):
            TokenTarget.for_provider("")


class TestMintedToken:
    def test_repr_hides_the_token(self) -> None:
        minted = MintedToken("secret-token", NOW)
        assert "secret-token" not in repr(minted)
        assert minted.token_type == "Bearer"

    def test_expiry_must_be_timezone_aware(self) -> None:
        with pytest.raises(ValueError):
            MintedToken(access_token="t", expires_at=datetime(2026, 1, 1))

    def test_empty_token_refused(self) -> None:
        with pytest.raises(ValueError):
            MintedToken("", NOW)


class TestRefusals:
    def test_consent_required_carries_the_link(self) -> None:
        exc = ConsentRequiredError(
            "grant_required",
            "https://app.example.com/connect/c/1",
            missing_scopes=["read"],
            provider="jira",
        )
        assert isinstance(exc, TokenBrokerError)
        assert (exc.code, exc.consent_url, exc.missing_scopes, exc.provider) == (
            "grant_required",
            "https://app.example.com/connect/c/1",
            ("read",),
            "jira",
        )

    def test_unavailable_has_retry_after(self) -> None:
        exc = BrokerUnavailableError("quota_exceeded", retry_after=30)
        assert exc.code == "quota_exceeded"
        assert exc.retry_after == 30
        assert str(BrokerUnavailableError()) == "unavailable"

    def test_not_granted_message(self) -> None:
        assert str(NotGrantedError("not_owner", "no")) == "not_owner: no"


class TestPrincipalContext:
    def test_unset_by_default(self) -> None:
        assert current_principal() is None

    def test_use_principal_sets_and_restores(self) -> None:
        p = principal()
        with use_principal(p):
            assert current_principal() is p
        assert current_principal() is None

    async def test_each_task_sees_its_own(self) -> None:
        async def who(user: str) -> str | None:
            with use_principal(principal(user)):
                await asyncio.sleep(0)
                found = current_principal()
                return found.user_id if found else None

        assert await asyncio.gather(who("a"), who("b")) == ["a", "b"]


class TestHelpers:
    async def test_connect_token_without_broker(self) -> None:
        with use_principal(principal()), pytest.raises(NotGrantedError) as exc:
            await connect_token("jira")
        assert exc.value.code == "no_broker"

    async def test_connect_token_without_principal(self) -> None:
        install_token_broker(RecordingBroker())
        with pytest.raises(NotGrantedError) as exc:
            await connect_token("jira")
        assert exc.value.code == "no_principal"

    async def test_connect_token_asks_for_the_provider(self) -> None:
        broker = RecordingBroker()
        install_token_broker(broker)
        assert installed_token_broker() is broker
        with use_principal(principal()):
            minted = await connect_token("gdrive", scopes=["drive.readonly"])
        assert minted.access_token == "token-1"
        assert broker.calls[0][1] == TokenTarget.for_provider("gdrive", scopes=["drive.readonly"])


class TestProtocol:
    def test_a_broker_is_a_token_broker(self) -> None:
        assert isinstance(RecordingBroker(), TokenBroker)

    def test_get_token_signature(self) -> None:
        params = list(inspect.signature(TokenBroker.get_token).parameters)
        assert params == ["self", "principal", "target"]
