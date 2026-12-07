# Call other MCP servers from your server

An MCP server built with `datarobot-genai-mcp` can serve the tools of other MCP servers next to its
own: a vendor's remote MCP server, a DataRobot MCP deployment, or a third-party stdio package. The
server is then those servers' client. It signs in to each one with a token minted for that server
alone, or with a team credential, and never passes the caller's own credential on. The MCP
specification forbids passing a caller's token through to another server, and this design follows
it.

## How it works

Each server your server calls is an *upstream*, declared once:

- **Listing.** The server lists an upstream's tools from a declared snapshot, without calling the
  upstream or minting a token.
- **Naming.** Each tool is served as `<namespace>__<tool>`, so a call goes to exactly one upstream.
  A name longer than 63 characters is cut and ends with 8 hex digits of its SHA-256.
- **Signing in.** Each upstream says how the server signs in to it: a token minted for it, a team
  credential, or nothing.
- **Headers.** The upstream receives only the credential the server chose, trace headers
  (`traceparent`, `tracestate`, `baggage`, `x-request-id`) and the proxy chain. The caller's
  `Authorization`, cookies, and `x-datarobot-*` headers never leave the server.
- **Loops.** Every request carries the chain of servers it came through, so a request that would
  visit a server twice fails at once.

## Declare upstreams

Declare upstreams in `app/upstreams.yaml`, or in the `MCP_UPSTREAMS` setting as a file path or as
the YAML itself. Name credentials by environment variable; never write a secret in the file.

```yaml
upstreams:
  # A vendor's remote MCP server, with a team credential.
  - id: docs
    kind: remote_mcp
    target: https://mcp.docs.example.com/mcp
    namespace: docs
    outbound_auth: static
    credential_env: DOCS_MCP_TOKEN

  # A DataRobot MCP deployment, called with a token minted for the user and listed from a
  # snapshot. A deployment always needs a credential: `minted`, or `static` with a key.
  - id: analytics
    kind: dr_mcp_deployment
    target: 6710f0c2a1b2c3d4e5f60718
    namespace: analytics
    outbound_auth: minted
    tool_snapshot:
      - name: run_query
        description: Run a read-only SQL query.
        read_only: true
        input_schema:
          type: object
          properties:
            sql: {type: string}

  # A third-party stdio package, started once and kept running.
  - id: fetch
    kind: stdio_package
    target: mcp-server-fetch
    namespace: fetch
    outbound_auth: none
    command: [python, -m, mcp_server_fetch]
```

Each upstream takes these fields:

| Field | What it holds |
|---|---|
| `id` | A unique id: lower-case letters and digits, joined by single hyphens |
| `kind` | `remote_mcp`, `dr_mcp_deployment`, or `stdio_package` |
| `target` | A remote server's `https` URL, a deployment id, or a package name |
| `namespace` | The prefix of the upstream's tool names: up to 20 lower-case letters, digits, and single underscores, starting with a letter |
| `outbound_auth` | How the server signs in: `minted`, `static`, or `none` (see below) |
| `provider` | For `minted` only: the connect broker provider whose token the upstream accepts, such as `github` |
| `audience`, `scopes` | For `minted` only: the token's audience (by default the upstream's MCP URL) and scopes |
| `credential_env` | For `static` over HTTP: the environment variable that holds the credential |
| `command`, `env`, `env_from` | For `stdio_package` only: how to start it, fixed environment values, and variables copied from the server's own environment |
| `tools_allow`, `tools_deny` | Serve only these tools, or all but these, by the upstream's own names |
| `tool_snapshot` | The upstream's tools: `name`, `title`, `description`, `read_only`, `input_schema` |
| `timeouts` | `connect_s`, `call_s`, and `list_s`, in seconds |
| `max_concurrency` | The most calls in flight to this upstream at once; 8 by default |

An upstream without a `tool_snapshot` is listed live once, with its own credential, and the list
is reused for five minutes. A `minted` upstream needs a snapshot, because listing must not mint a
token.

## Choose how the server signs in

The `outbound_auth` field decides what credential the upstream receives:

| `outbound_auth` | The upstream receives | Use it for |
|---|---|---|
| `minted` | A token minted for this upstream and this caller by the server's token broker | Per-user access, once the server has a token broker |
| `static` | The team credential in `credential_env` (or, for a stdio package, the variables in `env_from`) | Team access: every caller acts as that one account |
| `none` | No credential | A public server |

The caller's own credential is never an option for an MCP upstream: an `UpstreamSpec` with
`outbound_auth: caller_credential` is refused. A stdio package is one process with one identity,
so it takes `static` or `none` only.

> **Note:** A team server gets per-user `minted` tokens only through a token broker, which needs
> the deployment's own workload identity. Until then, a team server's upstreams use `static` or
> `none`.

## Serve the upstreams

Read the declarations and pass them to `create_mcp_server()`:

```python
from datarobot_genai_mcp.drmcp import create_mcp_server
from datarobot_genai_mcp.drmcp import load_upstreams

server = create_mcp_server(
    upstreams=load_upstreams("app/upstreams.yaml"),
)
server.run()
```

The server refuses to start when the upstreams can't be served as declared, and the error names
the upstream:

- Two upstreams share an id or a namespace.
- An upstream is the server itself, or Global MCP's `/proxy/mcp` route, which can call the server
  back. The builtin `/mcp` route is allowed.
- A `static` upstream's credential variable is not set.
- An upstream tool's name clashes with one of the server's own tools.
- A DataRobot deployment upstream publishes upstreams that lead back to this server.

## Call another service from a tool

A tool can also call a service as the current user, through the server's token broker. Pass the
broker to `create_mcp_server(token_broker=...)`, then use one of two helpers:

```python
import httpx

from datarobot_genai_mcp.drmcp import connect_token
from datarobot_genai_mcp.drmcp import dr_mcp_tool
from datarobot_genai_mcp.drmcp import on_behalf


@dr_mcp_tool(tags={"atlassian"})
async def list_projects() -> list[str]:
    """List the caller's Jira projects."""
    token = await connect_token("atlassian", scopes=["read:jira-work"])
    async with httpx.AsyncClient() as client:
        response = await client.get(
            "https://api.atlassian.com/ex/jira/<cloud-id>/rest/api/3/project",
            headers={"Authorization": token.authorization_header},
        )
    return [project["key"] for project in response.json()]


@dr_mcp_tool(tags={"team"})
async def team_summary() -> str:
    """Ask the team MCP server for a summary."""
    headers = await on_behalf("https://team-mcp.example.com/mcp").headers()
    ...
```

`connect_token(provider)` gets a provider token from the installed broker. The provider is the
name the broker knows the account by; the packaged connector tools ask for `jira`, `confluence`,
`google` and `microsoft`.
`on_behalf(audience).headers()` returns the `Authorization` header and the proxy chain for a call
to another MCP server.

When the user hasn't connected an account or granted access yet, the helpers raise
`ConsentRequiredError`. Let it propagate: the server turns it into a `needs_connection` result
with the link to fix it, and also sends the link as a URL elicitation to a client that supports
them. The user connects, then retries.

## How loops are stopped

A proxy loop forms when servers call each other in a circle, for example a team server that uses
Global MCP's `/proxy/mcp` while Global MCP proxies the team server. Three checks stop one:

1. **At startup.** The server refuses an upstream that is itself or Global MCP's `/proxy/mcp`, and
   walks what each DataRobot deployment upstream publishes in its `/metadata`.
2. **On every request.** Each server sends the chain it received plus its own id, in the
   `x-datarobot-mcp-via` header and in the request's `_meta` (`com.datarobot/via`), with a
   deadline (`com.datarobot/deadline`). A server refuses a request whose chain holds its own id
   (`loop_detected`), holds more than `MCP_PROXY_MAX_HOPS` servers (`too_many_hops`, 3 by default),
   or whose deadline has passed (`deadline_exceeded`). A refused `tools/list` lists no tools.
3. **In the tokens.** A token minted for one server is valid only for that server, and the
   platform broker refuses to mint when the requesting server already acts in the subject token.

Each server publishes its upstreams in `/metadata` as `upstreams: [{id, kind, target}]`, so others
can walk the graph before they call.

## Errors a proxied call returns

A proxied call that can't complete returns a tool error. Its structured body names the reason in
`error`, so a client can act on it:

| `error` | What happened | Extra fields |
|---|---|---|
| `needs_connection` | The user must connect an account, grant access, or reconnect | `reason`, `consentUrl`, `provider`, `missingScopes` |
| `not_granted` | The token broker refused, for a reason the user can't fix | `reason` |
| `broker_unavailable` | The token broker didn't answer; retry later | `reason`, `retryAfter` |
| `upstream_unavailable` | The upstream couldn't be reached or didn't complete the call | `upstream` |
| `loop_detected`, `too_many_hops`, `deadline_exceeded` | The chain check refused the call | `path` |

An error the upstream's own tool returns comes back as the upstream sent it.

## Settings

These settings configure upstreams and outbound tokens:

| Setting | Meaning | Default |
|---|---|---|
| `MCP_UPSTREAMS` | Upstream declarations: a file path, or the YAML or JSON itself | None |
| `MCP_UPSTREAM_ALLOWED_HOSTS` | Hosts an upstream may use even when internal, comma-separated, such as an in-cluster service | None |
| `MCP_PROXY_MAX_HOPS` | The most servers a request may have come through | `3` |
| `MCP_NODE_ID` | This server's id in the proxy chain | `mcp-deployment/<deployment id>` on a deployment |
| `MCP_EXTERNAL_TOKEN_ISSUER` | Expected issuer of the caller's `x-datarobot-external-access-token` | The first of `MCP_OAUTH_AUTHORIZATION_SERVERS` |
| `MCP_EXTERNAL_TOKEN_JWKS_URL` | Keys that sign that token. Without them it is never exchanged for another token | None |

## When to use upstreams

Upstreams fit when one server should offer tools that live elsewhere:

- **Use them** to give a team's agents one MCP endpoint that also serves a vendor's MCP server, a
  colleague's DataRobot MCP deployment, or a stdio package the team runs.
- **Use them** when each call must reach exactly one upstream and the list of tools must load
  without calling every upstream.
- **Don't use them** for DataRobot's own tools: mount the packaged tools in-process instead (see
  [the packaged server](packaged-server.md)), where each call uses the caller's credential.
- **Don't use them** to give every user their own credential to a stdio package: one process holds
  one identity. Prefer the vendor's remote MCP server with `minted` sign-in.
