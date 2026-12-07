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

"""Contract C-2: the token broker types, refusals, principal context and helpers."""

import asyncio
import base64
import dataclasses
import inspect
import json
from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest

from datarobot_genai_mcp.drmcputils import proxy_chain
from datarobot_genai_mcp.drmcputils.token_broker import BrokerUnavailableError
from datarobot_genai_mcp.drmcputils.token_broker import CachingTokenBroker
from datarobot_genai_mcp.drmcputils.token_broker import ConnectBroker
from datarobot_genai_mcp.drmcputils.token_broker import ConsentRequiredError
from datarobot_genai_mcp.drmcputils.token_broker import MintedToken
from datarobot_genai_mcp.drmcputils.token_broker import NotGrantedError
from datarobot_genai_mcp.drmcputils.token_broker import PlatformReissueBroker
from datarobot_genai_mcp.drmcputils.token_broker import Principal
from datarobot_genai_mcp.drmcputils.token_broker import StaticBroker
from datarobot_genai_mcp.drmcputils.token_broker import TokenBroker
from datarobot_genai_mcp.drmcputils.token_broker import TokenBrokerError
from datarobot_genai_mcp.drmcputils.token_broker import TokenTarget
from datarobot_genai_mcp.drmcputils.token_broker import act_chain
from datarobot_genai_mcp.drmcputils.token_broker import connect_token
from datarobot_genai_mcp.drmcputils.token_broker import current_principal
from datarobot_genai_mcp.drmcputils.token_broker import install_token_broker
from datarobot_genai_mcp.drmcputils.token_broker import installed_token_broker
from datarobot_genai_mcp.drmcputils.token_broker import on_behalf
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

    def __init__(self, *, expires_in: float = 300, delay: float = 0.0) -> None:
        self.calls: list[tuple[Principal, TokenTarget]] = []
        self.expires_in = expires_in
        self.delay = delay

    async def get_token(self, principal: Principal, target: TokenTarget) -> MintedToken:
        self.calls.append((principal, target))
        if self.delay:
            await asyncio.sleep(self.delay)
        return MintedToken.from_expires_in(f"token-{len(self.calls)}", self.expires_in)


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

    def test_cache_key_never_holds_the_token(self) -> None:
        key = principal().cache_key
        assert SUBJECT not in repr(key)
        assert key[:4] == ("t-1", "o-1", "u-1", "external_jwt")
        assert principal().cache_key == principal().cache_key
        assert principal(subject=None).cache_key != principal().cache_key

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
        assert target.provider_id == "jira"
        assert target.scopes == ("read:jira-work", "write:jira-work")

    def test_equal_scopes_compare_equal(self) -> None:
        a = TokenTarget.for_mcp_server("https://a.example.com/mcp", scopes=["b", "a", "a"])
        b = TokenTarget.for_mcp_server("https://a.example.com/mcp", scopes=["a", "b"])
        assert a == b
        assert hash(a) == hash(b)
        assert a.provider_id is None

    def test_needs_an_audience(self) -> None:
        with pytest.raises(ValueError):
            TokenTarget(kind="mcp_server", audience="")
        with pytest.raises(ValueError):
            TokenTarget.for_provider("")


class TestMintedToken:
    def test_repr_hides_the_token(self) -> None:
        minted = MintedToken.from_expires_in("secret-token", 60, now=NOW)
        assert "secret-token" not in repr(minted)
        assert minted.authorization_header == "Bearer secret-token"
        assert minted.expires_at == NOW + timedelta(seconds=60)

    def test_freshness_uses_the_skew(self) -> None:
        minted = MintedToken.from_expires_in("t", 90, now=NOW)
        assert minted.is_fresh(now=NOW)
        assert not minted.is_fresh(now=NOW + timedelta(seconds=31))
        assert minted.expires_in(now=NOW) == 90

    def test_expiry_must_be_timezone_aware(self) -> None:
        with pytest.raises(ValueError):
            MintedToken(access_token="t", expires_at=datetime(2026, 1, 1))

    def test_empty_token_refused(self) -> None:
        with pytest.raises(ValueError):
            MintedToken.from_expires_in("", 60)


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

    async def test_on_behalf_headers_carry_the_token_and_the_chain(self) -> None:
        broker = RecordingBroker()
        chain = proxy_chain.InboundChain(via=("globalmcp/proxy",), self_id="mcp-deployment/abc")
        token = proxy_chain.set_current_chain(chain)
        try:
            with use_principal(principal()):
                headers = await on_behalf("https://team.example.com/mcp", broker=broker).headers()
        finally:
            proxy_chain.reset_current_chain(token)
        assert headers == {
            "Authorization": "Bearer token-1",
            "x-datarobot-mcp-via": "globalmcp/proxy,mcp-deployment/abc",
        }
        assert broker.calls[0][1].kind == "mcp_server"


class TestCachingTokenBroker:
    async def test_reuses_a_fresh_token(self) -> None:
        inner = RecordingBroker()
        broker = CachingTokenBroker(inner)
        target = TokenTarget.for_provider("jira")
        first = await broker.get_token(principal(), target)
        again = await broker.get_token(principal(), target)
        assert first is again
        assert len(inner.calls) == 1

    async def test_users_and_targets_never_share(self) -> None:
        inner = RecordingBroker()
        broker = CachingTokenBroker(inner)
        await broker.get_token(principal("a"), TokenTarget.for_provider("jira"))
        await broker.get_token(principal("b"), TokenTarget.for_provider("jira"))
        await broker.get_token(principal("a"), TokenTarget.for_provider("gdrive"))
        assert len(inner.calls) == 3

    async def test_single_flight(self) -> None:
        inner = RecordingBroker(delay=0.01)
        broker = CachingTokenBroker(inner)
        target = TokenTarget.for_provider("jira")
        results = await asyncio.gather(*(broker.get_token(principal(), target) for _ in range(5)))
        assert len(inner.calls) == 1
        assert {r.access_token for r in results} == {"token-1"}

    async def test_nearly_expired_token_is_minted_again(self) -> None:
        inner = RecordingBroker(expires_in=30)
        broker = CachingTokenBroker(inner)
        target = TokenTarget.for_provider("jira")
        await broker.get_token(principal(), target)
        await broker.get_token(principal(), target)
        assert len(inner.calls) == 2

    async def test_refusals_are_not_cached(self) -> None:
        class Refusing:
            calls = 0

            async def get_token(self, principal: Principal, target: TokenTarget) -> MintedToken:
                Refusing.calls += 1
                raise ConsentRequiredError("connection_required", "https://x.example.com/c")

        broker = CachingTokenBroker(Refusing())
        for _ in range(2):
            with pytest.raises(ConsentRequiredError):
                await broker.get_token(principal(), TokenTarget.for_provider("jira"))
        assert Refusing.calls == 2

    async def test_invalidate_forces_a_new_mint(self) -> None:
        inner = RecordingBroker()
        broker = CachingTokenBroker(inner)
        target = TokenTarget.for_provider("jira")
        await broker.get_token(principal(), target)
        broker.invalidate(principal(), target)
        await broker.get_token(principal(), target)
        assert len(inner.calls) == 2

    async def test_bounded(self) -> None:
        broker = CachingTokenBroker(RecordingBroker(), max_entries=2)
        for user in ("a", "b", "c"):
            await broker.get_token(principal(user), TokenTarget.for_provider("jira"))
        assert len(broker._tokens) == 2


class TestStaticBroker:
    async def test_one_credential_for_all(self) -> None:
        minted = await StaticBroker("team-pat").get_token(None, TokenTarget.for_provider("x"))
        assert minted.authorization_header == "Bearer team-pat"
        assert minted.is_fresh()

    async def test_per_audience(self) -> None:
        broker = StaticBroker({"https://a.example.com/mcp": "a-key"})
        target = TokenTarget.for_mcp_server("https://a.example.com/mcp")
        assert (await broker.get_token(None, target)).access_token == "a-key"
        with pytest.raises(NotGrantedError):
            await broker.get_token(None, TokenTarget.for_mcp_server("https://b.example.com/mcp"))


class TestProtocolAndAdapters:
    @pytest.mark.parametrize(
        "broker",
        [
            RecordingBroker(),
            CachingTokenBroker(RecordingBroker()),
            StaticBroker("x"),
            PlatformReissueBroker(
                token_endpoint="https://hydra.example.com/oauth2/token",
                client_id="global-mcp",
                client_secret="s3cret",
            ),
            ConnectBroker(
                token_url="https://app.example.com/api/v2/genai/globalmcp/connect/v1/token/",
                actor_token=lambda: "actor",
            ),
        ],
    )
    def test_every_adapter_is_a_token_broker(self, broker: object) -> None:
        assert isinstance(broker, TokenBroker)

    def test_get_token_signature(self) -> None:
        params = list(inspect.signature(TokenBroker.get_token).parameters)
        assert params == ["self", "principal", "target"]

    def test_platform_broker_keeps_its_secret_private(self) -> None:
        broker = PlatformReissueBroker(
            token_endpoint="https://hydra.example.com/oauth2/token",
            client_id="global-mcp",
            client_secret="s3cret",
        )
        assert "s3cret" not in repr(vars(broker).get("client_secret", ""))


# --- The HTTP adapters ------------------------------------------------------------------

TOKEN_ENDPOINT = "https://hydra.example.com/oauth2/token"
CONNECT_URL = "https://app.example.com/api/v2/genai/globalmcp/connect/v1/token/"


def jwt_with(claims: dict[str, object]) -> str:
    def part(value: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256'})}.{part(claims)}.c2ln"


class Recorder:
    """An httpx MockTransport handler that records form posts and answers as told."""

    def __init__(self, status: int, body: object, headers: dict[str, str] | None = None) -> None:
        self.status, self.body, self.headers = status, body, headers or {}
        self.forms: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.forms.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        content_type = "application/problem+json" if self.status >= 400 else "application/json"
        return httpx.Response(
            self.status, json=self.body, headers={"content-type": content_type, **self.headers}
        )


def platform_broker(handler: Recorder, **kwargs: object) -> PlatformReissueBroker:
    return PlatformReissueBroker(
        token_endpoint=TOKEN_ENDPOINT,
        client_id="global-mcp",
        client_secret="s3cret",
        transport=httpx.MockTransport(handler),
        **kwargs,  # type: ignore[arg-type]
    )


class TestActChain:
    def test_nested_actors_outermost_first(self) -> None:
        token = jwt_with(
            {"sub": "u", "act": {"sub": "team-mcp", "act": {"client_id": "global-mcp"}}}
        )
        assert act_chain(token) == ["team-mcp", "global-mcp"]

    @pytest.mark.parametrize("token", [None, "", "not-a-jwt", "a.b.c", jwt_with({"sub": "u"})])
    def test_no_chain(self, token: str | None) -> None:
        assert act_chain(token) == []


class TestPlatformReissueBroker:
    async def test_mints_an_impersonating_token_for_the_audience(self) -> None:
        handler = Recorder(
            200, {"access_token": "minted", "expires_in": 3600, "token_type": "bearer"}
        )
        target = TokenTarget.for_mcp_server(
            "https://app.example.com/api/v2/deployments/d/directAccess/mcp", scopes=["mcp"]
        )
        minted = await platform_broker(handler).get_token(principal(), target)
        assert minted.authorization_header == "Bearer minted"
        assert 3500 < minted.expires_in() <= 3600
        assert handler.forms == [
            {
                "grant_type": "client_credentials",
                "client_id": "global-mcp",
                "client_secret": "s3cret",
                "assertion": "druser|u-1",
                "audience": "https://app.example.com/api/v2/deployments/d/directAccess/mcp",
                "scope": "mcp",
            }
        ]

    async def test_a_key_caller_gets_one_too(self) -> None:
        handler = Recorder(200, {"access_token": "minted", "expires_in": 60})
        minted = await platform_broker(handler).get_token(
            principal(subject=None), TokenTarget.for_mcp_server("aud")
        )
        assert minted.access_token == "minted"

    async def test_refusal_is_not_granted_without_the_secret(self) -> None:
        handler = Recorder(
            400, {"error": "invalid_request", "error_description": "audience not allowed"}
        )
        with pytest.raises(NotGrantedError) as exc:
            await platform_broker(handler).get_token(principal(), TokenTarget.for_mcp_server("aud"))
        assert (exc.value.code, exc.value.detail) == ("invalid_request", "audience not allowed")
        assert "s3cret" not in str(exc.value)

    async def test_throttled_and_down(self) -> None:
        with pytest.raises(BrokerUnavailableError) as exc:
            await platform_broker(Recorder(429, {}, {"Retry-After": "7"})).get_token(
                principal(), TokenTarget.for_mcp_server("a")
            )
        assert (exc.value.code, exc.value.retry_after) == ("quota_exceeded", 7)
        with pytest.raises(BrokerUnavailableError):
            await platform_broker(Recorder(503, {})).get_token(
                principal(), TokenTarget.for_mcp_server("a")
            )

    async def test_unreachable(self) -> None:
        def fail(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        broker = PlatformReissueBroker(
            token_endpoint=TOKEN_ENDPOINT,
            client_id="c",
            client_secret="s",
            transport=httpx.MockTransport(fail),
        )
        with pytest.raises(BrokerUnavailableError) as exc:
            await broker.get_token(principal(), TokenTarget.for_mcp_server("a"))
        assert exc.value.code == "unavailable"

    async def test_refuses_to_mint_back_for_itself(self) -> None:
        handler = Recorder(200, {"access_token": "never", "expires_in": 60})
        p = principal(subject=jwt_with({"sub": "u", "act": {"sub": "global-mcp"}}))
        with pytest.raises(NotGrantedError) as exc:
            await platform_broker(handler, actor_id="global-mcp").get_token(
                p, TokenTarget.for_mcp_server("a")
            )
        assert exc.value.code == "loop_detected"
        assert handler.forms == []

    async def test_too_many_actors(self) -> None:
        deep = {"sub": "a", "act": {"sub": "b", "act": {"sub": "c"}}}
        p = principal(subject=jwt_with({"sub": "u", "act": deep}))
        with pytest.raises(NotGrantedError) as exc:
            await platform_broker(Recorder(200, {})).get_token(p, TokenTarget.for_mcp_server("a"))
        assert exc.value.code == "too_many_hops"

    def test_from_env(self) -> None:
        env = {
            "DR_AUTH_TOKEN_ENDPOINT_URI": TOKEN_ENDPOINT,
            "DR_AUTH_CLIENT_ID": "global-mcp",
            "DR_AUTH_CLIENT_SECRET": "env-s3cret",
        }
        broker = PlatformReissueBroker.from_env(env)
        assert broker is not None and broker.token_endpoint == TOKEN_ENDPOINT
        assert "env-s3cret" not in repr(broker)
        assert PlatformReissueBroker.from_env({**env, "DR_AUTH_CLIENT_SECRET": ""}) is None
        no_endpoint = {k: v for k, v in env.items() if k != "DR_AUTH_TOKEN_ENDPOINT_URI"}
        assert PlatformReissueBroker.from_env(no_endpoint) is None
        fallback = PlatformReissueBroker.from_env(
            no_endpoint, default_token_endpoint="http://hydra:4444/oauth2/token"
        )
        assert fallback is not None and fallback.token_endpoint == "http://hydra:4444/oauth2/token"


def connect_broker(handler: Recorder, actor: object = "actor-jwt") -> ConnectBroker:
    async def actor_token() -> object:
        return actor

    return ConnectBroker(
        token_url=CONNECT_URL, actor_token=actor_token, transport=httpx.MockTransport(handler)
    )


def problem(code: str, status: int, **extra: object) -> dict[str, object]:
    return {
        "type": f"tag:datarobot.com,2026:global-mcp:connect:{code}",
        "title": code,
        "status": status,
        "detail": f"{code} detail",
        "code": code,
        **extra,
    }


class TestConnectBroker:
    async def test_posts_the_c3_exchange(self) -> None:
        handler = Recorder(
            200,
            {
                "access_token": "provider-token",
                "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "token_type": "Bearer",
                "expires_in": 600,
                "scope": "read",
            },
        )
        minted = await connect_broker(handler).get_token(
            principal(), TokenTarget.for_provider("google", scopes=["read"])
        )
        assert minted.access_token == "provider-token"
        assert handler.forms == [
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token": SUBJECT,
                "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
                "actor_token": "actor-jwt",
                "actor_token_type": "urn:ietf:params:oauth:token-type:jwt",
                "resource": "urn:datarobot:provider:google",
                "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "scope": "read",
            }
        ]

    @pytest.mark.parametrize(
        "code", ["connection_required", "grant_required", "reconnect_required"]
    )
    async def test_consent_refusals(self, code: str) -> None:
        handler = Recorder(
            403,
            problem(
                code, 403, consentUrl="https://app.example.com/c/1/page/", missingScopes=["write"]
            ),
        )
        with pytest.raises(ConsentRequiredError) as exc:
            await connect_broker(handler).get_token(principal(), TokenTarget.for_provider("jira"))
        assert (
            exc.value.code,
            exc.value.consent_url,
            exc.value.missing_scopes,
            exc.value.provider,
        ) == (
            code,
            "https://app.example.com/c/1/page/",
            ("write",),
            "jira",
        )

    @pytest.mark.parametrize(
        "code,status",
        [("quota_exceeded", 429), ("provider_unavailable", 503), ("unavailable", 503)],
    )
    async def test_unavailable(self, code: str, status: int) -> None:
        handler = Recorder(status, problem(code, status), {"Retry-After": "30"})
        with pytest.raises(BrokerUnavailableError) as exc:
            await connect_broker(handler).get_token(principal(), TokenTarget.for_provider("jira"))
        assert (exc.value.code, exc.value.retry_after) == (code, 30)

    @pytest.mark.parametrize(
        "code,status",
        [
            ("executor_not_allowed", 403),
            ("loop_detected", 403),
            ("invalid_scope", 400),
            ("not_owner", 403),
        ],
    )
    async def test_everything_else_is_not_granted(self, code: str, status: int) -> None:
        with pytest.raises(NotGrantedError) as exc:
            await connect_broker(Recorder(status, problem(code, status))).get_token(
                principal(), TokenTarget.for_provider("jira")
            )
        assert exc.value.code == code

    async def test_plain_401_is_an_unauthenticated_executor(self) -> None:
        with pytest.raises(NotGrantedError) as exc:
            await connect_broker(Recorder(401, {"detail": "Not authenticated"})).get_token(
                principal(), TokenTarget.for_provider("jira")
            )
        assert exc.value.code == "executor_unauthenticated"

    async def test_a_key_caller_is_refused_before_any_request(self) -> None:
        handler = Recorder(200, {})
        with pytest.raises(NotGrantedError) as exc:
            await connect_broker(handler).get_token(
                principal(subject=None), TokenTarget.for_provider("jira")
            )
        assert exc.value.code == "invalid_subject_token"
        assert handler.forms == []

    async def test_only_provider_targets(self) -> None:
        with pytest.raises(NotGrantedError) as exc:
            await connect_broker(Recorder(200, {})).get_token(
                principal(), TokenTarget.for_mcp_server("a")
            )
        assert exc.value.code == "invalid_target"

    async def test_no_actor_token(self) -> None:
        with pytest.raises(NotGrantedError) as exc:
            await connect_broker(Recorder(200, {}), actor="").get_token(
                principal(), TokenTarget.for_provider("jira")
            )
        assert exc.value.code == "executor_unauthenticated"

    async def test_sync_actor_token_callable(self) -> None:
        handler = Recorder(200, {"access_token": "t", "expires_in": 60})
        broker = ConnectBroker(
            token_url=CONNECT_URL,
            actor_token=lambda: "sync-actor",
            transport=httpx.MockTransport(handler),
        )
        await broker.get_token(principal(), TokenTarget.for_provider("jira"))
        assert handler.forms[0]["actor_token"] == "sync-actor"
        await broker.aclose()
