# Connecting hermes-fleetwatch to ChatGPT (M3c)

`hermes-fleetwatch-mcp` speaks MCP over stdio and over StreamableHTTP behind a bearer token.
This guide wires that server into ChatGPT's custom MCP server feature, and says plainly where
the two security models do not line up.

Everything marked **VERIFIED** was checked against the official documentation linked inline,
on 2026-12-09. Anything marked **UNVERIFIED** has not been run against a live ChatGPT
workspace by the author of this repo — the owner will, and should fix the note if reality
differs.

**Every command below works from any directory.** They tell `uv` where the project is with
`--directory`, so a terminal in `$HOME`, a tunnel client's working directory, and a desktop
MCP client that spawns the process from `/` all behave the same. Set the checkout path once,
in the shell or in the client's environment:

```bash
export FLEETWATCH_REPO=/absolute/path/to/hermes-monitor/repo   # the git checkout
```

`--directory` is a global `uv` flag (uv 0.4+; `uv run --help | grep -- --directory` confirms
your build has it). Without it, `uv run --extra mcp hermes-fleetwatch-mcp …` only resolves inside
the checkout and fails with `error: Failed to spawn: hermes-fleetwatch-mcp` anywhere else — the
mistake this guide used to make.

## 1. What the connector gets

Seven read-only tools, each answering with one DESIGN §3.2 envelope:

| tool | what it reads |
| --- | --- |
| `fleet_snapshot` | one consolidated read of every configured home: health, staleness, findings |
| `fleet_findings` | the same findings, flat and paginated |
| `fleet_status` | per-node topology and verdict summary (optionally one board, capped by `limit`) |
| `fleet_sessions` | session headers, newest or oldest first, keyset-paginated |
| `fleet_session_messages` | one session's transcript, redacted, char-capped |
| `fleet_session_search` | keyword search over messages (FTS), scoped to a profile |
| `fleet_session_relations` | parent/child and delegation edges the database actually records |

There is no write path, no shell, no process control, and no file access. Every tool also
declares the MCP `readOnlyHint` annotation, which matters on ChatGPT: **VERIFIED** — "Read-only
detection: We respect the `readOnlyHint` tool annotation… Tools without this hint are treated as
write actions", and write actions require confirmation (the approval can be remembered for a
conversation)
([custom MCP server docs](https://developers.openai.com/api/docs/guides/custom-mcp-server.md)).
So the seven tools are not treated as writes at all; a tool that lacked the hint would be.

## 2. The authentication reality check (read this before anything else)

**VERIFIED** — ChatGPT's custom MCP server setup offers three authentication options: **OAuth**,
**No authentication**, and **OAuth or no authentication**
([custom MCP server docs](https://developers.openai.com/api/docs/guides/custom-mcp-server.md)).
There is no "custom header" or "bearer token" option, and no field to paste
`HERMES_FLEETWATCH_TOKEN` into. A ChatGPT connector therefore cannot present this server's
bearer token.

That leaves two shapes that work, and one that does not:

| shape | auth | verdict |
| --- | --- | --- |
| **Secure MCP Tunnel** (private, outbound-only) | none at the server; OpenAI's tunnel is the transport | recommended; §3 |
| Public HTTPS endpoint + OAuth proxy in front | OAuth to ChatGPT, bearer to fleetwatch | possible, but the OAuth proxy is not shipped by this repo — out of scope for M3 |
| Public HTTPS endpoint with only the bearer token | — | does not work: ChatGPT has no way to send it |

Do not expose the server publicly with `--insecure` and hope the URL stays secret. `--insecure`
is only safe when the listener cannot be reached from anywhere but this machine, which is what
the tunnel gives you.

## 3. Secure MCP Tunnel, step by step

Secure MCP Tunnel is **OpenAI's own product**, not Cloudflare. **VERIFIED**
([Secure MCP Tunnel guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)):
`tunnel-client` runs inside your network, long-polls OpenAI over outbound HTTPS, forwards each
JSON-RPC request to your MCP server locally, and posts the response back. No inbound port, no
public hostname — a Cloudflare Tunnel is an alternative way to get a public HTTPS endpoint, not
this mechanism. (The M3c brief assumed `cloudflared ... --credentials-file`; the official
mechanism is `tunnel-client` driven by a `tunnel_id` from Platform tunnel settings. Treat the
Cloudflare route as a *different* topology that still needs the OAuth problem from §2 solved.)

Prerequisites (**VERIFIED**):

- a `tunnel_id` from [Platform tunnel settings](https://platform.openai.com/settings/organization/tunnels);
- a runtime API key for `tunnel-client` (its own key — not the fleetwatch token);
- Tunnels **Read + Manage** to create the tunnel, Tunnels **Read + Use** to run it;
- the tunnel associated with the **ChatGPT workspace** as well as the Platform organization,
  otherwise it never appears in the ChatGPT picker;
- a ChatGPT **Business, Enterprise or Edu** workspace: **VERIFIED** — custom MCP server
  connections are not available on personal accounts
  ([help article](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)).

### 3.1 Start the server on loopback, without the token

`tunnel-client` reaches the server from the same host, so nothing else can connect. Loopback
without a bearer token requires the explicit `--insecure` acknowledgement (that is what the flag
is for) **and an unset `HERMES_FLEETWATCH_TOKEN`**: if that variable is exported, the token is
enforced even with `--insecure`, and the tunnel would get `401` because ChatGPT has no header to
send. Start the tunnel-bound listener from a shell where the variable is not set:

```bash
unset HERMES_FLEETWATCH_TOKEN   # a token present in the environment is enforced regardless
uv run --directory "$FLEETWATCH_REPO" --extra mcp hermes-fleetwatch-mcp \
  --transport http --host 127.0.0.1 --port 8765 --insecure \
  --homes "$HOME/.hermes"
# stderr: hermes-fleetwatch-mcp: listening on http://127.0.0.1:8765/mcp (no auth, loopback only)
```

`--check` prints the resolved plan and exits; use it first if anything looks wrong:

```bash
uv run --directory "$FLEETWATCH_REPO" --extra mcp hermes-fleetwatch-mcp --transport http --host 127.0.0.1 --port 8765 \
  --insecure --homes "$HOME/.hermes" --check
```

If your workspace policy forbids an unauthenticated listener even on loopback, run it under a
token and point the tunnel at the stdio transport instead (§3.2, second variant) — stdio has no
listener at all.

### 3.2 Point tunnel-client at it

Install `tunnel-client` from Platform tunnel settings or the latest release of
[openai/tunnel-client](https://github.com/openai/tunnel-client/releases/latest), then
(**VERIFIED** commands, with this server substituted):

```bash
export CONTROL_PLANE_API_KEY="sk-..."   # tunnel-client's key; fleetwatch never reads it

# variant A — talk to the HTTP listener from §3.1
tunnel-client init \
  --sample sample_mcp_stdio_local \
  --profile fleetwatch \
  --tunnel-id tunnel_0123456789abcdef0123456789abcdef \
  --mcp-server-url http://127.0.0.1:8765/mcp
tunnel-client doctor --profile fleetwatch --explain
tunnel-client run --profile fleetwatch
```

```bash
# variant B — let tunnel-client spawn the server over stdio (no listener, no token at all)
tunnel-client init \
  --sample sample_mcp_stdio_local \
  --profile fleetwatch \
  --tunnel-id tunnel_0123456789abcdef0123456789abcdef \
  --mcp-command "uv run --directory /absolute/path/to/hermes-monitor/repo --extra mcp \
    hermes-fleetwatch-mcp --stdio --homes $HOME/.hermes"
tunnel-client doctor --profile fleetwatch --explain
tunnel-client run --profile fleetwatch
```

Keep `tunnel-client run` alive: **VERIFIED** — tool discovery and every call go through it, and
its local admin UI at `/ui` shows health, readiness and channel status before you test from
ChatGPT. **UNVERIFIED** — whether `--sample sample_mcp_stdio_local` exists on every
`tunnel-client` release; if it does not, `tunnel-client help quickstart` prints the profiles your
build ships.

### 3.3 Add the connector in ChatGPT

**VERIFIED**
([help article](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt),
[custom MCP server docs](https://developers.openai.com/api/docs/guides/custom-mcp-server.md)):

1. Open [chatgpt.com/plugins](https://chatgpt.com/plugins) (Business/Enterprise/Edu workspace,
   ChatGPT on the web).
2. Select the plus button → **Add custom MCP server**.
3. Enter a name (`fleetwatch`) and a description.
4. Under **Connection**, select **Tunnel**, then the tunnel you associated with this workspace
   (or paste its `tunnel_id`).
5. **Configure authentication** → **No authentication** — truthful here, because the tunnel is
   the whole transport and the listener is loopback-only (§2).
6. Review the risk warning, tick **I understand and want to continue**, then select
   **Create as a plugin**.
7. Review the discovered tools and metadata (all seven, each flagged read-only). Only
   admins/owners can **Publish** the plugin for the workspace — Admin Console → **Plugins** →
   **Drafts** → **Publish**; Enterprise/Edu testers can use it before it is published.

Older workspaces may still show the legacy flow (Admin Console → **Plugins** → **Manage Legacy
Apps** → **Drafts** → **Publish**, with **Configure tools** / **Refresh** for the tool list); it
ends in the same place.

The ChatGPT UI described in the M3c brief — "Settings → Connectors, developer mode" — is the
older path; **VERIFIED** current documentation routes through **Plugins**
([help article](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)).
Where a workspace still exposes developer mode, the connector list is the equivalent entry point.

## 4. Verification checklist

```bash
# 1. the server agrees with itself: transport, tools, exit 0
uv run --directory "$FLEETWATCH_REPO" --extra mcp hermes-fleetwatch-mcp --transport http --port 8765 --insecure \
  --homes "$HOME/.hermes" --check

# 2. the same over stdio; --check proves the transport and the tool list without a client
uv run --directory "$FLEETWATCH_REPO" --extra mcp hermes-fleetwatch-mcp --stdio --homes "$HOME/.hermes" --check
```

In ChatGPT, once the plugin exists — and, if you are not an admin/owner, once it has been
published — start a conversation and:

1. Type `@` in the prompt box, pick **fleetwatch**, and ask *"Call fleet_status and summarise
   which nodes are unhealthy."*
2. Ask for a page of sessions: *"Call fleet_sessions with profile maint-lead and limit 5."* The
   envelope looks like:

   ```json
   {
     "signal": "fleet.sessions",
     "value": {
       "items": [{"id": "20261209_132920_0a454a", "profile": "maint-lead",
                  "started_at": 1767000000, "last_activity_at": 1767000500,
                  "message_count": 12, "archived": false, "has_absorbed": false}],
       "count": 5, "limit": 5, "has_more": true,
       "next_cursor": "eyJ2IjoxLCJrIjoic2Vzc2lvbnMiLCJwIjoibWFpbnQtbGVhZCIsImQiOiJhc2MifQ"
     },
     "state": "ok", "source": "state.db", "read_at": 1767000600,
     "reason": null, "code": null
   }
   ```

3. Ask it to continue with that cursor: *"Call fleet_sessions again with the next_cursor you just
   got."* Page 2 must not repeat or skip a row. A cursor from a different profile, filter set or
   kind is refused with `E_CURSOR_INVALID` — that refusal is correct behaviour, not a bug.

### 4.1 Any other MCP client, over stdio

For a desktop client that launches servers itself (Claude Desktop, `mcp` CLI, an IDE), no
listener and no token are needed — the client owns the process:

```json
{
  "mcpServers": {
    "fleetwatch": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/hermes-monitor/repo",
               "--extra", "mcp", "hermes-fleetwatch-mcp",
               "--stdio", "--homes", "/Users/you/.hermes"]
    }
  }
}
```

`--directory` is not optional here: the client launches the process with **its own** working
directory, which is rarely the checkout, and without the flag `uv` cannot see the project's
virtualenv (`error: Failed to spawn: hermes-fleetwatch-mcp`). The path must be absolute — a
client does not inherit your shell's `FLEETWATCH_REPO`.

**Configuration precedence (this is the whole rule):** the server never guesses a config path.
It reads, in order, `--config PATH`, then `HERMES_FLEETWATCH_CONFIG`, then `--homes`; with none
of those it refuses with `rc 5` (`refusing to guess a HERMES_HOME`). `--config` and `--homes`
together are an error. A config file named by the environment wins over `--homes` silently, so
put the source of truth in one place: either pass `--homes`, or put
`"env": {"HERMES_FLEETWATCH_CONFIG": "/absolute/path/to/fleetwatch.json"}` in the client block
and drop `--homes` from `args`.

## 5. Troubleshooting

| symptom | cause | fix |
| --- | --- | --- |
| `rc 4` from the launcher | the `[mcp]` extra is not installed | `uv sync --extra mcp` |
| `rc 5`, "refusing to ..." | a *start* was refused for policy: no token, or a non-loopback bind without `--i-know-this-is-public` | follow the message; keep the bind on `127.0.0.1` for tunnel use. `--check` never fails on this — it prints `"would_start": false` and the refusal so you can see it before serving |
| tunnel does not appear in ChatGPT | tunnel not associated with the workspace, or missing Tunnels Read + Use | Platform tunnel settings → associations; ask the org owner for the role |
| ChatGPT shows tools but every call fails | `tunnel-client run` is not up, or points at the wrong URL/profile | `tunnel-client doctor --profile fleetwatch --explain`, check `/ui` |
| `401` from `curl` against the port | expected: bearer required unless `--insecure` | send `Authorization: Bearer $HERMES_FLEETWATCH_TOKEN`, or use the tunnel |
| `E_FORBIDDEN` in an envelope | `sessions.allow_profiles` does not list the profile | add it to the config, restart the server |
| `insufficient_evidence` / `E_SCHEMA_MISMATCH` | the home's `state.db` is missing, unreadable, or from a newer schema | the `reason` names the missing pieces; this is a refusal to guess, not a crash |
| a request dies after ~120 s | **VERIFIED** tunnel request deadline (also 10 MiB per serialized response, 600 requests/min) | ask for smaller pages: lower `limit`, set `max_chars` |

## 6. Privacy and blast radius

- **Default deny.** `sessions.allow_profiles` starts empty and the allowlist is enforced before
  the database is opened: an unlisted profile gets `E_FORBIDDEN`, identical in shape to an
  unknown one, so the connector cannot even probe which profiles exist.
- **Redaction at the boundary.** Every emitted string passes the redaction rules
  (`src/hermes_fleetwatch/core/redact.py`) — API keys, bearer tokens, `password=`-style
  assignments. Tool-result bodies are withheld by default: a `tool` row is summarised as the
  tool name, its call id and its arguments up to the character cap. Include the bodies
  explicitly with the `tools` selector — `tools: ["results"]` on `fleet_session_messages` or
  `fleet_session_search`, `--tools results` on the CLI — knowing they are the leakiest text in
  the database.
- **No secrets on disk are read.** The server never opens the agent's `auth.json` or `.env`, nor
  its model configuration. The static AST guard in `tests/test_readonly_invariants.py` (no
  write-mode `open`, every sqlite handle `mode=ro`, no process spawning) and
  `tests/test_sqlite_ro.py` (a read-only sweep leaves no `-wal`/`-shm` behind) are the proof;
  `tests/test_sessions.py` runs the same sweep over a synthetic database.
- **Untrusted text stays data.** Transcript content is returned as data; nothing in this server
  interprets a message as an instruction, and the server's MCP `instructions` say exactly that
  to the model.
- **Tunnel exposure.** With Secure MCP Tunnel the MCP server has no inbound port; the only
  reachable surface is the OpenAI-hosted tunnel endpoint, scoped to the workspace you associated.

## 7. What is NOT shipped yet

- **OAuth for the public-endpoint topology.** §2 says a public HTTPS endpoint needs OAuth in
  front of the bearer-token listener. This repo does not implement an OAuth authorization server;
  M3 ships the tunnel path only.
- **A `cloudflared` recipe.** Deliberately omitted rather than guessed: it solves public
  reachability, not authentication, and the brief's Cloudflare assumption does not match the
  documented tunnel mechanism. If you need a public endpoint, pair `cloudflared` (or any TLS
  terminator) with an OAuth proxy and follow §2's middle row.
- **Per-tool ChatGPT allowlists.** **VERIFIED** — the workspace admin can toggle tools per app
  in app settings after publishing; configuring that is a workspace action, described in the
  help article linked above, not a server feature.
