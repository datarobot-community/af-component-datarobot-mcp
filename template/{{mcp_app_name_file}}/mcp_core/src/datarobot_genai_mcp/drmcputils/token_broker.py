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

"""Outbound tokens: who a request acts for, what it needs a token for, and who mints it.

A server that calls another server on a user's behalf never passes the caller's own
credential on. It asks a :class:`TokenBroker` for a token minted for that one target, on
behalf of the request's :class:`Principal`, and fails closed when the broker refuses: a
refusal is never a reason to try another credential.

- :class:`Principal`: the user a request acts for, whatever credential the caller used.
  A server sets it per request (:func:`set_current_principal`); tools read it with
  :func:`current_principal`.
- :class:`TokenTarget`: what the token is for: another MCP server, a third-party
  provider's API (through the connect broker), or DataRobot's API.
- :class:`TokenBroker`: ``get_token(principal, target) -> MintedToken``. Adapters:
  :class:`PlatformReissueBroker` (a platform token impersonating the user, for DataRobot
  MCP deployments), :class:`ConnectBroker` (the connect broker's RFC 8693 token route),
  :class:`StaticBroker` (a configured service credential), and :class:`CachingTokenBroker`
  around any of them.
- Refusals: :class:`ConsentRequiredError` (the user must connect an account or grant access
  first; carries the link to do it), :class:`NotGrantedError`, :class:`BrokerUnavailableError`.

This module must not import fastmcp: the drtools connector clients take their tokens from
here too, and they install without it.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextvars
import hashlib
import inspect
import json
import os
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from typing import Literal
from typing import Protocol
from typing import cast
from typing import runtime_checkable

import httpx

PrincipalSource = Literal["api_key", "external_jwt", "platform"]
"""How the caller signed in.

- ``api_key``: a DataRobot API key (directly, or the per-user GenAI key the monolith adds).
- ``external_jwt``: an external IdP token (Okta over Cross-App Access), verified against
  its issuer's keys before it is trusted.
- ``platform``: a DataRobot platform token, e.g. the impersonated token the Envoy gateway
  puts in ``Authorization`` for a browser session.
"""

TokenTargetKind = Literal["mcp_server", "provider", "datarobot_api"]

ConsentCode = Literal["connection_required", "grant_required", "reconnect_required"]
"""The three refusals a user can fix themselves, by following the consent link."""

PROVIDER_RESOURCE_PREFIX = "urn:datarobot:provider:"
"""A provider's resource name on the connect broker: ``urn:datarobot:provider:<id>``."""

DEFAULT_REFRESH_SKEW = timedelta(seconds=60)
"""A cached token is used only while more than this is left before it expires."""

_FAR_FUTURE = datetime(9999, 12, 31, tzinfo=UTC)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _digest(secret: str | None) -> str | None:
    """Return a stable, non-reversible stand-in for a secret, for cache keys."""
    return hashlib.sha256(secret.encode()).hexdigest() if secret else None


@dataclass(frozen=True)
class Principal:
    """The user a request acts for, whatever credential the caller used.

    Minting needs only this, so a caller with an API key gets a minted token exactly
    like a caller with an Okta token.

    ``subject_token`` is a JWT the server has verified, or itself received from a gateway
    that verified it (Envoy's impersonated token), that a broker may exchange (RFC 8693).
    It is None for a caller that presented only an API key: a key is never a subject
    token. It is left out of ``repr``.
    """

    tenant_id: str
    org_id: str | None
    user_id: str
    subject_token: str | None = field(repr=False)
    source: PrincipalSource

    def __post_init__(self) -> None:
        if not self.tenant_id or not self.user_id:
            raise ValueError("A principal needs a tenant_id and a user_id.")

    @property
    def cache_key(self) -> tuple[str, str | None, str, PrincipalSource, str | None]:
        """Who this is, for a token cache: the ids, the source, and a digest of the
        subject token (never the token itself).
        """
        return (self.tenant_id, self.org_id, self.user_id, self.source, _digest(self.subject_token))


@dataclass(frozen=True)
class TokenTarget:
    """What a token is for.

    - ``mcp_server``: another MCP server. ``audience`` is the value the token's ``aud``
      must carry for that server; ``resource`` is its URL (RFC 8707), when known.
    - ``provider``: a third-party provider's API, through the connect broker.
      ``audience`` is ``urn:datarobot:provider:<id>``, e.g. ``atlassian``.
    - ``datarobot_api``: DataRobot's own API (a later phase of plan 2).

    ``scopes`` are kept sorted and without repeats, so equal targets compare equal.
    """

    kind: TokenTargetKind
    audience: str
    resource: str | None = None
    scopes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.audience:
            raise ValueError("A token target needs an audience.")
        object.__setattr__(self, "scopes", tuple(sorted(set(self.scopes))))

    @classmethod
    def for_provider(cls, provider_id: str, *, scopes: Sequence[str] = ()) -> TokenTarget:
        """Target a provider's API through the connect broker, e.g. ``for_provider("atlassian")``.

        Providers are OAuth authorities (``atlassian`` for Jira and Confluence, ``google``,
        ``microsoft``); the id goes to the broker unchanged.
        """
        if not provider_id:
            raise ValueError("A provider target needs a provider id.")
        return cls(
            kind="provider",
            audience=f"{PROVIDER_RESOURCE_PREFIX}{provider_id}",
            scopes=tuple(scopes),
        )

    @classmethod
    def for_mcp_server(
        cls, audience: str, *, resource: str | None = None, scopes: Sequence[str] = ()
    ) -> TokenTarget:
        """Another MCP server: ``aud`` = *audience*, optionally its URL as *resource*."""
        return cls(kind="mcp_server", audience=audience, resource=resource, scopes=tuple(scopes))

    @property
    def provider_id(self) -> str | None:
        """The provider id of a ``provider`` target, else None."""
        if self.kind == "provider" and self.audience.startswith(PROVIDER_RESOURCE_PREFIX):
            return self.audience[len(PROVIDER_RESOURCE_PREFIX) :]
        return None


@dataclass(frozen=True)
class MintedToken:
    """A token minted for one target. ``access_token`` is left out of ``repr``."""

    access_token: str = field(repr=False)
    expires_at: datetime
    token_type: str = "Bearer"

    def __post_init__(self) -> None:
        if not self.access_token:
            raise ValueError("A minted token can't be empty.")
        if self.expires_at.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware.")

    @classmethod
    def from_expires_in(
        cls,
        access_token: str,
        expires_in: float,
        *,
        token_type: str = "Bearer",
        now: datetime | None = None,
    ) -> MintedToken:
        """Build one from a token response's ``expires_in`` (seconds from *now*)."""
        issued = now or _utcnow()
        return cls(
            access_token=access_token,
            expires_at=issued + timedelta(seconds=float(expires_in)),
            token_type=token_type or "Bearer",
        )

    @classmethod
    def non_expiring(cls, access_token: str, *, token_type: str = "Bearer") -> MintedToken:
        """Wrap a configured credential that doesn't expire on its own (:class:`StaticBroker`)."""
        return cls(access_token=access_token, expires_at=_FAR_FUTURE, token_type=token_type)

    @property
    def authorization_header(self) -> str:
        """``"<token_type> <access_token>"``, ready for an ``Authorization`` header."""
        return f"{self.token_type} {self.access_token}"

    def expires_in(self, now: datetime | None = None) -> float:
        """Seconds left before it expires (negative once expired)."""
        return (self.expires_at - (now or _utcnow())).total_seconds()

    def is_fresh(
        self, *, skew: timedelta = DEFAULT_REFRESH_SKEW, now: datetime | None = None
    ) -> bool:
        """Return True while more than *skew* is left before it expires."""
        return self.expires_at - skew > (now or _utcnow())


@runtime_checkable
class TokenBroker(Protocol):
    """Mints a token for one target on behalf of one principal.

    Raises :class:`ConsentRequiredError`, :class:`NotGrantedError` or
    :class:`BrokerUnavailableError` instead of returning a token; a caller never falls
    back to another credential.
    """

    async def get_token(self, principal: Principal, target: TokenTarget) -> MintedToken: ...


class TokenBrokerError(Exception):
    """A broker did not mint. ``code`` says why; no token is ever part of the message."""

    code: str
    detail: str

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class ConsentRequiredError(TokenBrokerError):
    """The user must connect an account, grant access, or reconnect before a token exists.

    ``consent_url`` is where they do it; a client shows it to them (an MCP URL
    elicitation, or the link in a tool error). ``missing_scopes`` lists what an existing
    connection lacks, when the broker says.
    """

    code: ConsentCode
    consent_url: str
    missing_scopes: tuple[str, ...]
    provider: str | None

    def __init__(
        self,
        code: ConsentCode,
        consent_url: str,
        *,
        missing_scopes: Sequence[str] = (),
        provider: str | None = None,
        detail: str = "",
    ) -> None:
        super().__init__(code, detail)
        self.consent_url = consent_url
        self.missing_scopes = tuple(missing_scopes)
        self.provider = provider


class NotGrantedError(TokenBrokerError):
    """The broker refused, and the user can't fix it by consenting.

    ``code`` is the broker's reason, e.g. ``not_owner``, ``executor_not_allowed``,
    ``loop_detected``, ``invalid_subject_token``; or, raised before any broker is asked,
    ``no_principal`` (the request names no user) and ``no_broker`` (none is configured).
    """


class BrokerUnavailableError(TokenBrokerError):
    """The broker couldn't answer (down, timed out, over quota). ``retry_after`` is in
    seconds, when the broker said.
    """

    retry_after: float | None

    def __init__(
        self, code: str = "unavailable", detail: str = "", *, retry_after: float | None = None
    ) -> None:
        super().__init__(code, detail)
        self.retry_after = retry_after


# --- The principal of the current request -------------------------------------------

_current_principal: contextvars.ContextVar[Principal | None] = contextvars.ContextVar(
    "datarobot_genai_current_principal", default=None
)


def current_principal() -> Principal | None:
    """Return the principal the current request acts for, or None when it names no user."""
    return _current_principal.get()


def set_current_principal(principal: Principal | None) -> contextvars.Token[Principal | None]:
    """Set the current request's principal; pass the returned token to
    :func:`reset_current_principal` when the request ends.
    """
    return _current_principal.set(principal)


def reset_current_principal(token: contextvars.Token[Principal | None]) -> None:
    """Undo :func:`set_current_principal`."""
    _current_principal.reset(token)


@contextmanager
def use_principal(principal: Principal | None) -> Iterator[Principal | None]:
    """Run a block as *principal*: ``with use_principal(p): ...``."""
    token = set_current_principal(principal)
    try:
        yield principal
    finally:
        reset_current_principal(token)


# --- The broker this process uses -----------------------------------------------------

_installed_broker: list[TokenBroker] = []


def install_token_broker(broker: TokenBroker | None) -> None:
    """Make *broker* the one :func:`connect_token`, :func:`on_behalf` and the connector
    clients use. A server installs it at startup; None removes it.
    """
    _installed_broker.clear()
    if broker is not None:
        _installed_broker.append(broker)


def installed_token_broker() -> TokenBroker | None:
    """Return the broker installed with :func:`install_token_broker`, or None."""
    return _installed_broker[0] if _installed_broker else None


def _require_broker_and_principal(broker: TokenBroker | None) -> tuple[TokenBroker, Principal]:
    broker = broker or installed_token_broker()
    if broker is None:
        raise NotGrantedError("no_broker", "This server has no token broker configured.")
    principal = current_principal()
    if principal is None:
        raise NotGrantedError("no_principal", "The request doesn't name a user to act for.")
    return broker, principal


async def connect_token(
    provider: str, *, scopes: Sequence[str] = (), broker: TokenBroker | None = None
) -> MintedToken:
    """Get a token for *provider*'s API (e.g. ``"atlassian"``), for the current request's user.

    Asks the installed broker (or *broker*). Raises :class:`ConsentRequiredError` when the
    user must connect an account or grant access first, :class:`NotGrantedError` with code
    ``no_broker`` or ``no_principal`` when there is no broker or no user, and the
    broker's own refusals otherwise.
    """
    found_broker, principal = _require_broker_and_principal(broker)
    return await found_broker.get_token(
        principal, TokenTarget.for_provider(provider, scopes=scopes)
    )


@dataclass(frozen=True)
class OnBehalf:
    """Credentials for one outbound call to *target*, for the current request's user.

    Built by :func:`on_behalf`. :meth:`headers` mints (or reuses) a token and returns the
    headers to send: ``Authorization`` and the proxy chain (``x-datarobot-mcp-via``), so
    the server called can refuse a loop.
    """

    target: TokenTarget
    broker: TokenBroker | None = None

    async def token(self) -> MintedToken:
        """Return the minted token. Raises like :func:`connect_token`."""
        found_broker, principal = _require_broker_and_principal(self.broker)
        return await found_broker.get_token(principal, self.target)

    async def headers(self) -> dict[str, str]:
        """Return ``{"Authorization": "Bearer <token>", "x-datarobot-mcp-via": "<chain>"}``."""
        from datarobot_genai_mcp.drmcputils import proxy_chain

        minted = await self.token()
        return {"Authorization": minted.authorization_header, **proxy_chain.outbound_headers()}


def on_behalf(
    audience: str,
    *,
    resource: str | None = None,
    scopes: Sequence[str] = (),
    broker: TokenBroker | None = None,
) -> OnBehalf:
    """Credentials to call another MCP server as the current user.

    ``await on_behalf("https://team-mcp.example.com/mcp").headers()`` mints a token with
    ``aud`` = *audience*. Use :func:`connect_token` for a provider's API instead.
    """
    return OnBehalf(
        TokenTarget.for_mcp_server(audience, resource=resource, scopes=scopes), broker=broker
    )


# --- Adapters --------------------------------------------------------------------------


class CachingTokenBroker:
    """Caches another broker's tokens per (principal, target) until they are nearly expired.

    - A token is reused while more than ``refresh_skew`` is left.
    - Concurrent requests for the same key share one mint (single flight).
    - Refusals are not cached.
    - :meth:`invalidate` drops one entry, e.g. after the target answered 401.
    """

    def __init__(
        self,
        inner: TokenBroker,
        *,
        refresh_skew: timedelta = DEFAULT_REFRESH_SKEW,
        max_entries: int = 10_000,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._inner = inner
        self._refresh_skew = refresh_skew
        self._max_entries = max_entries
        self._clock = clock
        self._tokens: dict[tuple[Any, ...], MintedToken] = {}
        self._inflight: dict[tuple[Any, ...], asyncio.Future[MintedToken]] = {}

    @staticmethod
    def _key(principal: Principal, target: TokenTarget) -> tuple[Any, ...]:
        return (*principal.cache_key, target)

    async def get_token(self, principal: Principal, target: TokenTarget) -> MintedToken:
        key = self._key(principal, target)
        cached = self._tokens.get(key)
        if cached is not None and cached.is_fresh(skew=self._refresh_skew, now=self._clock()):
            return cached
        inflight = self._inflight.get(key)
        if inflight is not None:
            return await asyncio.shield(inflight)
        future: asyncio.Future[MintedToken] = asyncio.get_running_loop().create_future()
        self._inflight[key] = future
        try:
            minted = await self._inner.get_token(principal, target)
        except BaseException as exc:
            future.set_exception(exc)
            # The waiters see it; retrieve it here so an unawaited future isn't reported.
            future.exception()
            raise
        else:
            future.set_result(minted)
            self._store(key, minted)
            return minted
        finally:
            del self._inflight[key]

    def _store(self, key: tuple[Any, ...], minted: MintedToken) -> None:
        self._tokens.pop(key, None)
        self._tokens[key] = minted
        if len(self._tokens) > self._max_entries:
            now = self._clock()
            for stale in [
                k
                for k, t in self._tokens.items()
                if not t.is_fresh(skew=self._refresh_skew, now=now)
            ]:
                del self._tokens[stale]
            while len(self._tokens) > self._max_entries:
                del self._tokens[next(iter(self._tokens))]

    def invalidate(self, principal: Principal, target: TokenTarget) -> None:
        """Forget the cached token for (principal, target)."""
        self._tokens.pop(self._key(principal, target), None)


class RoutingTokenBroker:
    """Sends each target to the broker for its kind, e.g. ``provider`` targets to the
    connect broker and ``mcp_server`` targets to :class:`PlatformReissueBroker`.

    A kind with no broker is refused (:class:`NotGrantedError` ``no_broker``).
    """

    def __init__(self, brokers: Mapping[TokenTargetKind, TokenBroker]) -> None:
        self._brokers = dict(brokers)

    async def get_token(self, principal: Principal, target: TokenTarget) -> MintedToken:
        broker = self._brokers.get(target.kind)
        if broker is None:
            raise NotGrantedError("no_broker", f"No token broker mints {target.kind} tokens here.")
        return await broker.get_token(principal, target)

    def invalidate(self, principal: Principal, target: TokenTarget) -> None:
        """Forward to the target's broker, when it caches."""
        invalidate = getattr(self._brokers.get(target.kind), "invalidate", None)
        if callable(invalidate):
            invalidate(principal, target)


class StaticBroker:
    """A configured service credential, the same for every caller.

    Only for targets whose configuration says so (an upstream with ``outbound_auth:
    static``): every user then acts as that one account. *tokens* is one credential for
    every audience, or a mapping from audience to credential.
    """

    def __init__(self, tokens: str | Mapping[str, str], *, token_type: str = "Bearer") -> None:
        self._tokens = tokens
        self._token_type = token_type

    async def get_token(self, principal: Principal | None, target: TokenTarget) -> MintedToken:
        if isinstance(self._tokens, str):
            token = self._tokens
        else:
            token = self._tokens.get(target.audience, "")
        if not token:
            raise NotGrantedError(
                "no_static_credential", f"No credential is configured for {target.audience}."
            )
        return MintedToken.non_expiring(token, token_type=self._token_type)


def act_chain(token: str | None) -> list[str]:
    """Return the actors in a JWT's RFC 8693 ``act`` claim, outermost first.

    Reads the claims without checking the signature: use it only on a token the server
    already trusts (a verified subject token). Each actor is named by its ``sub`` (else
    ``client_id``). Anything unreadable is an empty chain.
    """
    if not token:
        return []
    parts = token.split(".")
    if len(parts) != 3:
        return []
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (binascii.Error, ValueError):
        return []
    chain: list[str] = []
    actor = claims.get("act") if isinstance(claims, dict) else None
    while isinstance(actor, dict) and len(chain) < 32:
        name = actor.get("sub") or actor.get("client_id")
        if isinstance(name, str) and name:
            chain.append(name)
        actor = actor.get("act")
    return chain


def _retry_after(response: httpx.Response) -> float | None:
    """Read ``Retry-After`` as seconds: a number, or an HTTP date."""
    raw = response.headers.get("retry-after", "").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - _utcnow()).total_seconds())


def _json_body(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _short(text: Any, limit: int = 300) -> str:
    """Return a broker's own explanation, cut short; never a request field."""
    return str(text)[:limit] if text else ""


class _FormPostingBroker:
    """Shared HTTP plumbing: one pooled client, form posts, no secrets in errors."""

    def __init__(self, *, timeout_s: float, transport: httpx.AsyncBaseTransport | None) -> None:
        self.timeout_s = timeout_s
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(self.timeout_s),
                follow_redirects=False,
            )
        return self._client

    async def _post(self, url: str, data: Mapping[str, str]) -> httpx.Response:
        try:
            return await self._http().post(
                url, data=dict(data), headers={"Accept": "application/json"}
            )
        except httpx.TimeoutException:
            raise BrokerUnavailableError("unavailable", "The token endpoint timed out.") from None
        except httpx.HTTPError as exc:
            raise BrokerUnavailableError(
                "unavailable", f"The token endpoint could not be reached ({type(exc).__name__})."
            ) from None

    async def aclose(self) -> None:
        """Close the pooled HTTP client."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None


class PlatformReissueBroker(_FormPostingBroker):
    """Mints a DataRobot platform token that impersonates the principal, with ``aud`` =
    the target: for upstreams that trust the platform, such as DataRobot MCP deployments.

    It is the OAuth 2.0 client-credentials grant with DataRobot's impersonation
    contract: the client posts ``assertion=druser|<user id>`` to the token endpoint, and
    the client must be allowed to impersonate and to ask for the audience
    (``audience=<target audience>``; ``scope`` when the target names scopes).

    Refuses (:class:`NotGrantedError` ``loop_detected``) when ``actor_id`` already acts in
    the principal's subject token (its RFC 8693 ``act`` chain), so a token can't be used
    to come back to the server that minted it; ``too_many_hops`` when that chain is
    longer than *max_hops*.
    """

    def __init__(
        self,
        *,
        token_endpoint: str,
        client_id: str,
        client_secret: str,
        actor_id: str | None = None,
        max_hops: int = 3,
        timeout_s: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(timeout_s=timeout_s, transport=transport)
        self.token_endpoint = token_endpoint
        self.client_id = client_id
        self._client_secret = client_secret
        self.actor_id = actor_id
        self.max_hops = max_hops

    def __repr__(self) -> str:
        return (
            f"PlatformReissueBroker(token_endpoint={self.token_endpoint!r}, "
            f"client_id={self.client_id!r})"
        )

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        default_token_endpoint: str | None = None,
    ) -> PlatformReissueBroker | None:
        """Build one from ``DR_AUTH_TOKEN_ENDPOINT_URI``, ``DR_AUTH_CLIENT_ID`` and
        ``DR_AUTH_CLIENT_SECRET``, or None when any is missing.

        *default_token_endpoint* stands in for an unset ``DR_AUTH_TOKEN_ENDPOINT_URI``.
        """
        env = os.environ if environ is None else environ

        def read(name: str) -> str:
            return (env.get(name) or "").strip()

        endpoint = read("DR_AUTH_TOKEN_ENDPOINT_URI") or (default_token_endpoint or "")
        client_id, client_secret = read("DR_AUTH_CLIENT_ID"), read("DR_AUTH_CLIENT_SECRET")
        if not (endpoint and client_id and client_secret):
            return None
        return cls(token_endpoint=endpoint, client_id=client_id, client_secret=client_secret)

    def _check_actor_chain(self, principal: Principal) -> None:
        chain = act_chain(principal.subject_token)
        if self.actor_id and self.actor_id in chain:
            raise NotGrantedError(
                "loop_detected", f"{self.actor_id} already acts in this token: {' -> '.join(chain)}"
            )
        if len(chain) >= self.max_hops:
            raise NotGrantedError("too_many_hops", f"The token already has {len(chain)} actors.")

    async def get_token(self, principal: Principal, target: TokenTarget) -> MintedToken:
        self._check_actor_chain(principal)
        data = {
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self._client_secret,
            "assertion": f"druser|{principal.user_id}",
            "audience": target.audience,
        }
        if target.scopes:
            data["scope"] = " ".join(target.scopes)
        response = await self._post(self.token_endpoint, data)
        body = _json_body(response)
        if response.status_code == httpx.codes.OK and isinstance(body.get("access_token"), str):
            try:
                expires_in = float(body.get("expires_in") or 0)
            except (TypeError, ValueError):
                expires_in = 0
            if body["access_token"] and expires_in > 0:
                return MintedToken.from_expires_in(
                    body["access_token"], expires_in, token_type="Bearer"
                )
            raise BrokerUnavailableError(
                "unavailable", "The token endpoint answered without a usable token."
            )
        if response.status_code == httpx.codes.TOO_MANY_REQUESTS:
            raise BrokerUnavailableError("quota_exceeded", retry_after=_retry_after(response))
        if response.status_code >= 500:
            raise BrokerUnavailableError(
                "unavailable",
                f"The token endpoint answered {response.status_code}.",
                retry_after=_retry_after(response),
            )
        raise NotGrantedError(
            _short(body.get("error"), 64) or "not_granted",
            _short(body.get("error_description"))
            or f"The token endpoint answered {response.status_code}.",
        )


_TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
_JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"
_ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
_CONSENT_CODES: frozenset[str] = frozenset(
    {"connection_required", "grant_required", "reconnect_required"}
)
_UNAVAILABLE_CODES = frozenset({"quota_exceeded", "provider_unavailable", "unavailable"})


def _looks_like_jwt(token: str) -> bool:
    parts = token.split(".")
    return len(parts) == 3 and all(parts)


class ConnectBroker(_FormPostingBroker):
    """Client for the connect broker's token route (plan 3, contract C-3).

    ``POST <token_url>`` (``.../connect/v1/token/``), form-encoded RFC 8693: the
    principal's ``subject_token``, this server's own ``actor_token`` (from
    *actor_token*, called per mint, sync or async), and
    ``resource=urn:datarobot:provider:<id>``. The broker's refusals map to
    :class:`ConsentRequiredError` (``connection_required``, ``grant_required``,
    ``reconnect_required``), :class:`BrokerUnavailableError` (``quota_exceeded``,
    ``provider_unavailable``, ``unavailable``) and :class:`NotGrantedError` (everything
    else). A principal without a subject token is refused with ``invalid_subject_token``
    before anything is sent: an API key is never a subject token.
    """

    def __init__(
        self,
        *,
        token_url: str,
        actor_token: Callable[[], Any],
        timeout_s: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(timeout_s=timeout_s, transport=transport)
        self.token_url = token_url
        self._actor_token = actor_token

    def __repr__(self) -> str:
        return f"ConnectBroker(token_url={self.token_url!r})"

    async def _actor(self) -> str:
        value = self._actor_token()
        if inspect.isawaitable(value):
            value = await value
        if not isinstance(value, str) or not value:
            raise NotGrantedError(
                "executor_unauthenticated", "This server has no actor token to present."
            )
        return value

    async def get_token(self, principal: Principal, target: TokenTarget) -> MintedToken:
        provider = target.provider_id
        if provider is None:
            raise NotGrantedError(
                "invalid_target", "The connect broker mints provider tokens only."
            )
        subject = principal.subject_token
        if not subject:
            raise NotGrantedError(
                "invalid_subject_token",
                "This caller has no platform token to exchange; an API key never is one.",
            )
        data = {
            "grant_type": _TOKEN_EXCHANGE_GRANT,
            "subject_token": subject,
            "subject_token_type": _JWT_TOKEN_TYPE
            if _looks_like_jwt(subject)
            else _ACCESS_TOKEN_TYPE,
            "actor_token": await self._actor(),
            "actor_token_type": _JWT_TOKEN_TYPE,
            "resource": target.audience,
            "requested_token_type": _ACCESS_TOKEN_TYPE,
        }
        if target.scopes:
            data["scope"] = " ".join(target.scopes)
        response = await self._post(self.token_url, data)
        body = _json_body(response)
        if response.status_code == httpx.codes.OK:
            token = body.get("access_token")
            try:
                expires_in = float(body.get("expires_in") or 0)
            except (TypeError, ValueError):
                expires_in = 0
            if isinstance(token, str) and token and expires_in > 0:
                return MintedToken.from_expires_in(token, expires_in, token_type="Bearer")
            raise BrokerUnavailableError(
                "unavailable", "The connect broker answered without a usable token."
            )
        code = body.get("code") if isinstance(body.get("code"), str) else ""
        detail = _short(body.get("detail"))
        if (
            code in _CONSENT_CODES
            and isinstance(body.get("consentUrl"), str)
            and body["consentUrl"]
        ):
            missing = body.get("missingScopes")
            raise ConsentRequiredError(
                cast(ConsentCode, code),
                body["consentUrl"],
                missing_scopes=[m for m in missing if isinstance(m, str)]
                if isinstance(missing, list)
                else (),
                provider=provider,
                detail=detail,
            )
        if code in _UNAVAILABLE_CODES or (not code and response.status_code >= 500):
            raise BrokerUnavailableError(
                code or "unavailable", detail, retry_after=_retry_after(response)
            )
        if not code and response.status_code == httpx.codes.UNAUTHORIZED:
            code = "executor_unauthenticated"
        raise NotGrantedError(
            code or "not_granted", detail or f"The connect broker answered {response.status_code}."
        )
