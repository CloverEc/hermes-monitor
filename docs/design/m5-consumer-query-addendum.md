# M5c consumer query endpoint addendum

Status: implementation addendum for the M5c local consumer bridge.
This document is **not** a contract revision. It describes the local
`POST /v1/consumer/query` surface served by `hermes-fleetwatch federation serve`
(alias `hub`). The frozen M5 contract v1.1 delta
(`docs/design/m5-contract-v1.1-delta.md`) is unchanged and remains authoritative
for the node↔Hub wire protocol.

## Scope and contract status

`POST /v1/consumer/query` is a **local bridge surface**, not part of the frozen
node↔Hub wire contract. It sits in front of `HubCore` and translates one
consumer request into the existing in-process query path
(`HubQueryClient` → `HubCore.consumer_request`). It does not add, remove, or
reinterpret node↔Hub routes (`/v1/join` through `/v1/poll`), which are delegated
unchanged to `HubCore.handle`.

The endpoint exists so that a local MCP client (`hermes-fleetwatch-mcp
--consumer-config PATH`) can reach a manually started Hub over loopback HTTPS
with mutual TLS and receive one ordinary M5c query envelope. It is not a remote
public API and confers no new node protocol capability. Any future promotion of
this surface into the node↔Hub contract requires a new contract revision and
review; this addendum does not do that.

## Listener and transport

- Manual start only. `federation serve --config PATH` starts one foreground
  HTTPS listener; nothing is auto-started, installed, or enabled as a service.
- Loopback by default (`127.0.0.1`). A non-loopback `listen_host` is refused
  unless `--allow-non-loopback` is passed explicitly. IPv6 listen addresses are
  not supported by this server.
- **Mutual TLS is mandatory.** The server context requires peer certificates
  (`ssl.CERT_REQUIRED`) with TLS 1.2 as the minimum version. There is no
  plain-HTTP or client-cert-optional mode. Server certificate/key and client CA
  paths are explicit absolute files in config; no implicit path, environment,
  or Hermes-profile discovery is performed.
- Response header `X-FleetWatch-Hub-Fingerprint` carries the Hub signing key
  fingerprint on every served response (consumer query and delegated node
  routes). Clients pin this fingerprint via the explicit consumer-auth file.
- Request logs never include headers or bodies, so bearer tokens are not
  logged. Configuration `repr`/error messages likewise do not expose key or
  token material.

## Authentication and scope binding

Two independent checks guard the endpoint:

1. **mTLS client certificate** — validated by the TLS listener against the
   configured client CA before HTTP handling. A missing peer certificate is
   refused (`E_AUTH_DENIED`, HTTP 403 if it reaches the handler).
2. **Consumer bearer token** — `Authorization: Bearer <token>`, loaded from the
   explicit mode-0600 consumer-auth file (`version: 1`, `hub_url`,
   `hub_fingerprint`, `consumer_id`, `token`, `protocol_versions`). A missing,
   malformed, or unknown token is refused with HTTP 401 `E_AUTH_DENIED`; a
   revoked consumer is refused with HTTP 401 `E_CONSUMER_REVOKED`. Refusal
   bodies never echo the presented token.
3. **Scope binding** — after authentication, the query goes through
   `HubQueryClient` → `HubCore.consumer_authorize`/`consumer_request`, which
   enforces the consumer's configured `nodes`, `boards`, `profiles`, `kinds`,
   `max_detail`, and rolling per-minute rate limit. `max_detail` gates whether
   non-summary kinds are allowed; `kinds` is an allowlist of effective request
   kinds. Denials fail closed and are not filled in from local data.

## Request shape

The request body is one JSON object:

```json
{"tool": "fleet_task_detail", "node_key": "<node key>", "args": {"board": "alpha", "task_id": "t1"}}
```

- Only the keys `tool`, `node_key`, and `args` are accepted. `tool` and
  `node_key` must be non-empty strings; `args` is optional and, when present,
  must be an object. Unknown top-level keys, invalid JSON, a non-object body,
  an empty `tool` or `node_key`, or non-object `args` are rejected with HTTP
  400 `E_SCHEMA_MISMATCH`.
- `tool` is one of the existing MCP tool names understood by
  `HubQueryClient` (`TOOL_KINDS`); the 18-tool inventory is unchanged. An
  unknown tool name yields an ordinary envelope with `state: "unknown"`,
  `code: "E_REQUEST_UNKNOWN"`.
- `args` is validated per tool by the query builder; invalid arguments yield an
  ordinary envelope with `state: "unknown"`, `code: "E_SCHEMA_MISMATCH"`.
- A continuation token supplied in `args.cursor` is verified and bound to the
  consumer, node, kind, and query parameters using the Hub cursor keyring
  (HMAC-protected `fwq2` tokens in v1.1 mode); invalid, expired, or replayed
  cursors fail closed (`E_CURSOR_INVALID`).

## Response shape and no-oracle rule

A successful HTTP request returns one ordinary M5c envelope (same fields as the
query layer: `node_key`, `signal`, `value`, `state`, `code`, `reason`,
`read_at`, `truncated`, optional `has_more`/`next_cursor`, and so on), always
with HTTP 200 even when the envelope reports a query failure such as
`E_NOT_FOUND`, `E_SCHEMA_MISMATCH`, `E_REQUEST_UNKNOWN`, `E_RATE_LIMITED`, or
`E_TRANSPORT_UNAVAILABLE`.

**No-oracle invariant (v1.1 delta §2 C4 / §10 N-2):** internal local denial
codes must never appear raw on the consumer wire. Where the local layer raises
`E_NOT_FOUND` or `E_ALLOWLIST_DENIED` (from query building, hub consumer-scope
authorization, or node replies), the consumer envelope canonicalises this to:

```
state = "unknown"
code = "E_NOT_FOUND"
reason = "not found"
value = null
```

This canonicalisation is unconditional for all request kinds, including v1.0
kinds such as `task_detail` when requested through the consumer route; a denied
v1.0 kind is indistinguishable from a missing resource, unknown board/profile,
or unknown node. Other local not-found-like signals (`E_FORBIDDEN`,
`E_KANBAN_SCOPE_AMBIGUOUS`) follow the same canonicalisation in the render and
safe-code paths. Audit records retain only metadata (consumer id, node, kind,
outcome, canonical code, byte count); they never store query content or tokens.

## Size and rate caps

- Consumer query request body: capped at 512 KiB (`_MAX_CONSUMER_BODY`). A
  larger declared `Content-Length` is rejected with HTTP 413
  `E_BODY_TOO_LARGE`.
- Delegated node-protocol routes keep the contract request cap of 256 KiB
  (`MAX_REQUEST_BODY_BYTES`), also returning HTTP 413 `E_BODY_TOO_LARGE` when
  exceeded.
- Query page construction passes the contract page budget of 256 KiB
  (`PAGE_MAX_BYTES`; page item cap `PAGE_MAX_ITEMS = 200`, default page limit
  50) to `consumer_request`; the contract's snapshot/item/content limits from
  `limits.py` continue to apply.
- Consumer requests are rate-limited per consumer (default 30 per rolling 60
  seconds, or the configured `rate_limit_per_min`). Exceeding the limit yields
  an envelope with `state: "unreachable"`, `code: "E_RATE_LIMITED"`,
  `retryable: true`, and `retry_after_s`.
- Query waits are bounded by `hub.query_timeout_s` (default 30 s); a timeout
  becomes an unreachable envelope rather than a local fallback read.

## Error responses

Transport/request-level failures use non-200 HTTP statuses with a coded JSON
body; query-level outcomes use HTTP 200 with an ordinary envelope.

| HTTP | Code | When |
| --- | --- | --- |
| 400 | `E_SCHEMA_MISMATCH` | Invalid JSON, non-object body, unknown top-level key, empty `tool`/`node_key`, non-object `args`, or invalid `Content-Length` |
| 401 | `E_AUTH_DENIED` | Missing, malformed, or unknown bearer token (reason is generic: `authentication failed` / `missing consumer token`) |
| 401 | `E_CONSUMER_REVOKED` | Authenticated consumer has been revoked |
| 403 | `E_AUTH_DENIED` | Client certificate missing at the handler (mTLS normally rejects the handshake first) |
| 405 | `E_REQUEST_UNKNOWN` | `GET /v1/consumer/query` (only POST is defined) |
| 413 | `E_BODY_TOO_LARGE` | Declared consumer body exceeds 512 KiB (or delegated route body exceeds 256 KiB) |
| 200 | envelope codes | Query outcomes, including canonical `E_NOT_FOUND`, `E_SCHEMA_MISMATCH`, `E_REQUEST_UNKNOWN`, `E_RATE_LIMITED`, `E_CURSOR_INVALID`, transport unreachable codes, and `E_INTERNAL` fallback |

Auth refusal bodies are coded error objects (`error`/`code` plus a generic
`reason`), never a query envelope and never containing token material. Any
unrecognised error code from the query layer is mapped to `E_INTERNAL` rather
than leaking an internal code.

## Relation to the frozen v1.1 contract

- The frozen file `docs/design/m5-contract-v1.1-delta.md` is **not modified**
  by this addendum. Its rules for node enrollment, join/hello/auth, snapshots,
  long-poll, request kinds, state vocabulary, cursor tokens, redaction, and
  no-oracle remain the normative node↔Hub wire contract.
- This addendum documents an implementation-local adapter surface in the Hub
  serve module. It reuses the contract's envelope, error taxonomy, scope model,
  size budgets, and no-oracle rule, but its HTTP path, bearer-token
  authentication, and manual foreground listener are not part of that wire
  contract.
- `federation serve` still exposes the frozen node routes unchanged on the same
  listener; the consumer path is distinguished solely by
  `/v1/consumer/query`. No protocol version bump is implied or performed by
  this surface.
- If the consumer bridge is later moved into the contract, it must be specified
  in a reviewed contract revision rather than treated as covered retroactively
  by this addendum.
