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

## 0. Plan matrix — which surface can actually run a custom MCP server

**VERIFIED** — ChatGPT *web* custom MCP servers are a paid-plan feature: "Custom MCP server
connections and full MCP support are available for ChatGPT Business and Enterprise/Edu customers
on ChatGPT web"
([help article 12584461](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)).
Plans outside that list — e.g. Plus — therefore cannot add a custom MCP server at
`chatgpt.com/plugins` (inferred from the exclusive availability list, not a verbatim sentence).
So a Plus user who is already running MCPs is running them on a *different* surface. The matrix,
and where this server fits each one:

| surface | plan gate | how FleetWatch attaches |
| --- | --- | --- |
| **Codex CLI** (local stdio) | none — Codex spawns local processes | `codex mcp add hermes-fleetwatch -- uv run --directory <repo> --extra mcp hermes-fleetwatch-mcp --stdio --config <cfg>`; §4.2 |
| **ChatGPT directory connectors** | varies per connector | only if FleetWatch is a published directory app — it is not, so this is **not** a path to *this* server |
| **Responses API `mcp` tool + Secure MCP Tunnel** | works on a personal Platform org | associate the tunnel with the **personal Platform organization** and call it with `tunnel_id`; §3 |
| **ChatGPT web custom MCP server** | Business / Enterprise / Edu only | §3–§4 in full |

**VERIFIED on this machine (2026-12-09):** `codex --version` → `codex-cli 0.163.0`, and
`codex mcp list` shows two enabled stdio servers (`github`, `j-quants-doc-mcp`) — so Codex is a
working stdio MCP host **here**, with no workspace gate. (Owner-reported context, not a verified
account fact: this account's ChatGPT plan does not expose ChatGPT-web custom MCP servers, and
`codex login status` reports only "Logged in using ChatGPT", so the plan tier itself is not
asserted here. Codex stdio is the shortest path regardless; §4.2 has the exact command.)

## 1. What the connector gets

Seventeen read-only tools, each answering with one DESIGN §3.2 envelope:

| tool | what it reads |
| --- | --- |
| `fleet_snapshot` | one consolidated read of every configured home: health, staleness, findings |
| `fleet_findings` | the same findings, flat and paginated |
| `fleet_status` | per-node topology and verdict summary (optionally one board, capped by `limit`) |
| `fleet_sessions` | session headers, newest or oldest first, keyset-paginated |
| `fleet_session_messages` | one session's transcript, redacted, char-capped |
| `fleet_session_search` | keyword search over messages (FTS), scoped to a profile |
| `fleet_session_relations` | parent/child and delegation edges the database actually records |
| `fleet_usage` | token/cost aggregates over the usage ledger, grouped and paginated ([contract](fleet-usage.md)) |
| `fleet_agents` | agent inventory from durable session columns, with usage and delegation roll-ups ([contract](fleet-usage.md)) |
| `fleet_providers` | configured providers and delegation role routes per allow-listed profile, read from local config: model names, `host[:port]`, and whether the ledger saw the provider ([contract](fleet-providers.md)) |
| `fleet_provider_limits` | one row per profile/provider whose limit, quota, reset and plan fields are all `null` with a closed `NA_*` reason ([contract](fleet-providers.md)) |
| `fleet_info` | the running FleetWatch process's own identity: distribution version, build kind, the commit captured once at import (no re-read, never a guessed SHA), the import instant, and a minimal tool fingerprint. Server-scoped, so it sits outside the profile/board permission gate, and it never reports the gateway's `code_version`/`code_sha` — those stay in `fleet_status` ([contract](config.md#fleet_info-server-self-identification-fm-35)) |
| `fleet_boards` | the boards named in `boards.include`, each with host identity, counts by status and last activity; an unreadable board keeps a coded row instead of vanishing ([contract](kanban.md)) |
| `fleet_tasks` | one allowed board's task rows, offset-paged with `has_more` / `next_offset`, titles redacted and the page bounded by a byte budget ([contract](kanban.md)) |
| `fleet_task_detail` | one task by id, with a redacted body excerpt, parent/child links and comment/event **counts** only; an unknown id is `E_NOT_FOUND` ([contract](kanban.md)) |
| `fleet_task_comments` | one task's comments, newest first, **bodies off by default** (id/author/created_at/chars/has_body only); opted-in excerpts are redacted and capped at 2,000 chars, the document stays under the 65,536-byte guard, and `has_more`/`next_offset` page the full history ([contract](kanban.md)) |
| `fleet_task_events` | one board's or one task's events, newest first, payloads reduced to allowlisted scalars with `payload_omitted`/`payload_truncated`; `has_more`/`next_offset` page the full history and the raw payload blob is never returned ([contract](kanban.md)) |
| `fleet_workers` | open task claims per board from `task_runs`, tagged host/home/board with claim and heartbeat ages — a liveness caveat, not a liveness verdict ([contract](kanban.md)) |

There is no write path, no shell, no process control, and no file access. Every tool also
declares the MCP `readOnlyHint` annotation, which matters on ChatGPT: **VERIFIED** — "Read-only
detection: We respect the `readOnlyHint` tool annotation… Tools without this hint are treated as
write actions", and write actions require confirmation (the approval can be remembered for a
conversation)
([custom MCP server docs](https://developers.openai.com/api/docs/guides/custom-mcp-server.md)).
So the eighteen tools are not treated as writes at all; a tool that lacked the hint would be.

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

- `tunnel-client` is a **separate binary**. It is **not** bundled with the ChatGPT web app or the
  desktop client; install it from [Platform tunnel settings](https://platform.openai.com/settings/organization/tunnels)
  or the latest [openai/tunnel-client release](https://github.com/openai/tunnel-client/releases/latest),
  and keep the runbook pointed at that release URL rather than hard-coding a version.
- It runs inside your network, long-polls OpenAI over outbound HTTPS, and **forwards each JSON-RPC
  request to a local MCP endpoint** — either a local HTTP URL (`--mcp-server-url`) or a stdio
  command it spawns (`--mcp-command`). No inbound port, no public hostname.
- A Cloudflare Tunnel is a *different* topology (a public HTTPS endpoint) and still needs §2's
  OAuth problem solved; it is not this mechanism. (The M3c brief assumed
  `cloudflared ... --credentials-file`; the official mechanism is `tunnel-client` driven by a
  `tunnel_id` from Platform tunnel settings.)

**UNVERIFIED — tunnel-client flags.** The binary is not installed on the author's machine
(checked 2026-12-09), so this guide only names flags the official guide shows
(`init --sample/--profile/--tunnel-id/--mcp-command/--mcp-server-url`, `doctor --profile`,
`run --profile`). The guide documents **no** flag for attaching an `Authorization` header to the
local endpoint; whether your build can inject the bearer token is unverified — check
`tunnel-client run --help` and `tunnel-client init --help` before relying on §3.2 variant A. Where
a name is uncertain, `tunnel-client help quickstart` prints what that build ships.

Prerequisites (**VERIFIED**):

- a `tunnel_id` from [Platform tunnel settings](https://platform.openai.com/settings/organization/tunnels);
- a runtime API key for `tunnel-client` (its own key — not the fleetwatch token);
- Tunnels **Read + Manage** to create the tunnel, Tunnels **Read + Use** to run it;
- the tunnel associated with the target OpenAI context — the **ChatGPT workspace** for the
  ChatGPT-web connector, or the **personal Platform organization** for the Responses API on a
  personal account (the guide: "For personal accounts, use the personal Platform organization that
  belongs to that account"). A tunnel wired only to a personal org does not appear in an
  Enterprise/Edu workspace picker, and vice versa;
- for the ChatGPT-web connector specifically, a ChatGPT **Business, Enterprise or Edu** workspace:
  **INFERRED** from the exclusive availability list (§0) — custom MCP server connections are not
  available on personal accounts; the help article states the positive availability, not this
  negative.

### 3.1 Start the HTTP listener on loopback, behind its bearer token

`tunnel-client` forwards to a **local** endpoint, so bind loopback and keep the bearer token on —
the server's normal, authenticated shape:

```bash
export HERMES_FLEETWATCH_TOKEN="$(openssl rand -hex 24)"   # the name is http.auth_env's default
uv run --directory "$FLEETWATCH_REPO" --extra mcp hermes-fleetwatch-mcp \
  --transport http --host 127.0.0.1 --port 8765 \
  --homes "$HOME/.hermes"
# stderr: hermes-fleetwatch-mcp: listening on http://127.0.0.1:8765/mcp (token)
# with the token unset this exact command refuses to start (rc 5) and prints:
#   refusing to start the HTTP transport without a bearer token: set HERMES_FLEETWATCH_TOKEN
#   (or pass --insecure to listen unauthenticated on loopback only)
# add --insecure to that command and it starts unauthenticated instead:
#   hermes-fleetwatch-mcp: listening on http://127.0.0.1:8765/mcp (no auth, loopback only)
```

A request without the header is refused with `401`. `--check` prints the resolved listener plan
and exits without serving:

```bash
uv run --directory "$FLEETWATCH_REPO" --extra mcp hermes-fleetwatch-mcp --transport http --host 127.0.0.1 --port 8765 \
  --homes "$HOME/.hermes" --check
```

`--insecure` (an unauthenticated loopback listener) is only for a throw-away local test, and only
with `HERMES_FLEETWATCH_TOKEN` unset: if the variable is exported the token is enforced even with
`--insecure`, and the tunnel client has no header to satisfy it. Prefer the token.

### 3.2 Point tunnel-client at it

Install `tunnel-client` from Platform tunnel settings or the latest release of
[openai/tunnel-client](https://github.com/openai/tunnel-client/releases/latest), then
(**VERIFIED** command shapes, with this server substituted):

```bash
export CONTROL_PLANE_API_KEY="sk-..."   # tunnel-client's key; fleetwatch never reads it

# variant A — HTTP listener from §3.1, forwarded to the loopback URL
tunnel-client init \
  --sample sample_mcp_stdio_local \
  --profile fleetwatch \
  --tunnel-id tunnel_0123456789abcdef0123456789abcdef \
  --mcp-server-url http://127.0.0.1:8765/mcp
tunnel-client doctor --profile fleetwatch --explain
tunnel-client run --profile fleetwatch
```

Variant A only works if `tunnel-client` attaches `Authorization: Bearer
$HERMES_FLEETWATCH_TOKEN` to the forwarded request; the official guide shows no flag for that, so
treat it as **UNVERIFIED**. If your build cannot, variant B avoids the question entirely — or put
a small header-injecting proxy in front of the loopback listener.

```bash
# variant B — let tunnel-client spawn the server over stdio (no listener, no token, no header)
unset HERMES_FLEETWATCH_TOKEN
tunnel-client init \
  --sample sample_mcp_stdio_local \
  --profile fleetwatch \
  --tunnel-id tunnel_0123456789abcdef0123456789abcdef \
  --mcp-command "uv run --directory /absolute/path/to/hermes-monitor/repo --extra mcp \
    hermes-fleetwatch-mcp --stdio --homes $HOME/.hermes"
tunnel-client doctor --profile fleetwatch --explain
tunnel-client run --profile fleetwatch
```

Variant B is the path most likely to work unmodified: `tunnel-client` owns the process, so there
is no listener, no bearer, and no header to inject.

**RECOMMENDED (operational guidance, not sourced from official docs)** — prefer one tunnel per MCP
server; a dedicated tunnel keeps a scoped server from being multiplexed with others sharing a
tunnel. (The tunnel guide describes a tunnel as exposing one private MCP endpoint but does not
state this preference.)

Keep `tunnel-client run` alive: **VERIFIED** — tool discovery and every call go through it, and its
local admin UI at `/ui` (loopback-only by default) shows health, readiness and channel status
before you test from ChatGPT. **UNVERIFIED** — whether `--sample sample_mcp_stdio_local` exists on
every `tunnel-client` release; if it does not, `tunnel-client help quickstart` prints the profiles
your build ships.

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
5. **Configure authentication** → **No authentication** — truthful for variant B (stdio: the
   tunnel owns the process, there is no listener) and, for variant A, only once you have confirmed
   `tunnel-client` injects the loopback bearer itself (§3.2); if it does not, fix the header path
   first or every call returns `401`.
6. Review the risk warning, tick **I understand and want to continue**, then select
   **Create as a plugin**.
7. Review the discovered tools and metadata (all eighteen, each flagged read-only). Only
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

### 4.2 Codex CLI (the shortest path without a workspace gate)

Codex runs MCP servers as local stdio processes, so there is no workspace gate and no tunnel
(§0). **VERIFIED on this machine (2026-12-09):** `codex-cli 0.163.0`, and `codex mcp list` shows
two enabled stdio servers. Register FleetWatch once — the part after `--` is spawned directly, so
give it an absolute `uv` path (from `command -v uv`) and absolute paths, because Codex does not
expand your shell's `$FLEETWATCH_REPO`:

```bash
codex mcp add hermes-fleetwatch -- /Users/you/.local/bin/uv run --directory /absolute/path/to/hermes-monitor/repo --extra mcp hermes-fleetwatch-mcp --stdio --config /absolute/path/to/fleetwatch.json
codex mcp list   # hermes-fleetwatch now appears as an enabled stdio server
```

Swap `--config /absolute/path/to/fleetwatch.json` for `--homes /Users/you/.hermes` if you keep no
config file — the precedence rule in §4.1 still applies, so pass one or the other, never both. No
token, listener or tunnel is involved: Codex owns the process, exactly like any other stdio client
in §4.1. **UNVERIFIED** — the exact `codex mcp add` flags on releases other than `codex-cli
0.163.0`; run `codex mcp add --help` if your build differs.

## 5. Troubleshooting

| symptom | cause | fix |
| --- | --- | --- |
| `rc 4` from the launcher | the `[mcp]` extra is not installed | `uv sync --extra mcp` |
| `rc 5`, "refusing to ..." | a *start* was refused for policy: no token, or a non-loopback bind without `--i-know-this-is-public` | follow the message; keep the bind on `127.0.0.1` for tunnel use. `--check` never fails on this — it prints `"would_start": false` and the refusal so you can see it before serving |
| tunnel does not appear in ChatGPT | tunnel not associated with the workspace, or missing Tunnels Read + Use | Platform tunnel settings → associations; ask the org owner for the role |
| ChatGPT shows tools but every call fails | `tunnel-client run` is not up, or points at the wrong URL/profile | `tunnel-client doctor --profile fleetwatch --explain`, check `/ui` |
| `401` from `curl` against the port | expected: bearer required unless `--insecure` | send `Authorization: Bearer $HERMES_FLEETWATCH_TOKEN`, or use the tunnel |
| `E_NOT_FOUND` in an envelope | the profile is not in `sessions.allow_profiles` — or does not exist; the answer is deliberately identical | add it to the config, restart the server |
| `insufficient_evidence` / `E_SCHEMA_MISMATCH` | the home's `state.db` is missing, unreadable, or from a newer schema | the `reason` names the missing pieces; this is a refusal to guess, not a crash |
| a request dies after ~120 s | **VERIFIED** tunnel request deadline (also 10 MiB per serialized response, 600 requests/min) | ask for smaller pages: lower `limit`, set `max_chars` |

## 6. Privacy and blast radius

- **Default deny.** `sessions.allow_profiles` starts empty and the allowlist is enforced before
  the database or log is opened: an unlisted profile gets `E_NOT_FOUND`, byte-identical to an
  unknown one, so the connector cannot even probe which profiles exist. The exclusion covers
  names, ids, log lines, goals, cron jobs, gateway locks, usage totals, counts, aggregate
  deltas and evidence paths; board identity fields referencing an unlisted profile read as
  `null`, exactly like `unassigned`.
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
