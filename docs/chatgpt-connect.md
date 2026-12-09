# Connecting ChatGPT (and other remote clients) to hermes-fleetwatch — M3c

> Outline only. M3b ships the server and its local transports; the guide for exposing it to a
> hosted connector lands in M3c. Nothing here is a security recommendation yet.

## 1. What the connector gets

- The 7 read-only tools (`fleet_snapshot`, `fleet_findings`, `fleet_status`, `fleet_sessions`,
  `fleet_session_messages`, `fleet_session_search`, `fleet_session_relations`) and their
  JSON Schemas from `src/hermes_fleetwatch/schema/`.
- One §3.2 envelope per call. No write path, no shell, no process control.

## 2. Topology

- `hermes-fleetwatch-mcp --transport streamable-http --host 127.0.0.1 --port 8765` behind a
  tunnel (Cloudflare Tunnel / Tailscale Funnel / an SSH reverse tunnel) — decide which one,
  with a worked example per option.
- Why the process stays on loopback: the bearer token is the only credential, and `auth.json`
  is never read.

## 3. Token handling

- `HERMES_FLEETWATCH_TOKEN` generation and rotation; `401` behaviour; what happens on restart.
- Where the token lives in the tunnel config, and why it must not be committed.

## 4. Client setup

- ChatGPT connector: action schema import, OpenAPI-vs-MCP choice, tool allowlist.
- Claude Desktop / other MCP clients: `mcpServers` snippet for stdio and for HTTP.

## 5. Operational notes

- `sessions.allow_profiles` is the only transcript scope; what to expose for a shared bot.
- Rate/size limits: `limit` clamp, `response_budget_bytes`, `max_message_chars`.
- Verifying "read-only": the `-wal`/`-shm` mtime check and the AST guard in
  `tests/test_readonly_invariants.py`.
