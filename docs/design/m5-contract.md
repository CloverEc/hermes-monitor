# M5 Federation Wire Contract (normative, v1.0) — Frozen M5a

**Status:** FROZEN CONTRACT (docs only). Companion to `m5-hub-federation.md`; this file is
normative for wire format, auth header, error codes, state names, provisional numeric limits,
compatibility rules and the M5b contract test list. All numeric limits here are **provisional;
real-host values need owner approval at install**.

## 1. Transport and endpoints

- Base: `https://<hub-fqdn>/v1` (Tailscale Serve terminates TLS and forwards to Hub on
  `127.0.0.1`; direct-TLS mode binds tailnet IP only). HTTPS only; no plaintext fallback.
- Node→Hub only. Requests are HTTP/1.1 with `Content-Type: application/json;
  charset=utf-8` and `X-FleetWatch-Protocol: 1.0`. All bodies are one JSON object, UTF-8,
  bounded (max 256 KiB request/page; snapshot ≤64 KiB).
- Endpoints (node calls Hub):
  - `POST /v1/join` — unauthenticated invite enrollment (invite-bound proof of possession).
  - `POST /v1/hello` — signed; opens a session, negotiates version/capabilities; returns `hello_ack`.
  - `POST /v1/heartbeat` — signed; returns `heartbeat_ack`.
  - `GET /v1/poll?wait_s=25` — signed long-poll; held ≤25s; returns at most one Hub→node message
    (`request`, `cancel`, `snapshot_ack`, `revocation_notice`) or HTTP 204 when idle.
  - `POST /v1/messages` — signed; node→Hub `snapshot`, `snapshot_delta`, `response`, `error`.
  - `POST /v1/cancel` — signed; Hub→node cancellation by `request_id`.
- Hub never dials nodes; FleetWatch opens no listening socket on nodes.

## 2. Authentication header and signing

Node requests (hello/heartbeat/poll/messages/cancel) carry (single header line; wrapped here
for readability):

```
Authorization: FleetWatch-Ed25519 key_id="<credential_id>", node_id="<node_key>",
  ts="<unix_seconds>", nonce="<32-lower-hex>", seq="<monotonic-int>", sig="<base64url>"
X-FleetWatch-Body-SHA256: <64-lower-hex sha256 of raw body bytes>
X-FleetWatch-Protocol: 1.0
```

- `sig` is unpadded base64url (no `=`), Ed25519 over the UTF-8 canonical string
  (newline-separated, exactly these 9 lines, LF `\n`, no trailing newline):
  `FLEETWATCH-ED25519-V1`, `METHOD`, `PATH` (exact request target including query as sent),
  `TS`, `NONCE`, `BODY_SHA256_HEX` (empty body ⇒ sha256 of empty bytes), `NODE_ID`
  (`node_key`), `KEY_ID` (`credential_id`), `SEQ` (decimal string).
- Hub verifies signature, recomputes body hash from raw bytes, requires `|now_ts - ts| ≤ 120s`,
  rejects a `(key_id, node_id, nonce)` seen within the 10-minute nonce cache (`E_REPLAY`),
  requires `seq` strictly greater than the last accepted value for the session/credential
  (`E_REPLAY`), and checks revocation on every request.
- Session `seq`: `hello` uses `seq=1`; each subsequent request in the session increments by ≥1.
  A new hello starts a new `session_id`; old session state is discarded.
- Join proof (no long-lived credential yet): body carries `invite_token` (hashed at Hub),
  `node_key`, `home_rel`, `public_key` (Ed25519), attributes, `ts`, `nonce`, and `proof` =
  Ed25519 signature by the new key over `FLEETWATCH-JOIN-V1\n` + sha256(invite_token) +
  `\n` + `hub_fingerprint` + `\n` + `node_key` + `\n` + `home_rel` + `\n` + `public_key` +
  `\n` + `ts` + `\n` + `nonce`.
- Consumer auth for the Hub read surface (`hub_*` tools on the existing MCP and CLI) is the
  existing MCP bearer mechanism: `Authorization: Bearer <consumer_token>` (stored hashed at
  Hub) mapped to a consumer scope; consumer tokens never authenticate node endpoints and node
  keys never authorize consumer tools.
- Signing keys never leave the node; Hub never sends private keys or credentials' secrets.

## 3. Message schemas (required fields; unknown fields ignored)

- `hello` (node→Hub): `type:"hello"`, `protocol_version:"1.0"`, `schema_version:1`,
  `node_key`, `node_key_scope:{node_key, home}`, `home_rel`, `hostname`,
  `hermes_version`, `fleetwatch_version`, `capabilities:[...]`, `seq:1`.
  `hello_ack` (Hub→node): `type:"hello_ack"`, `protocol_version:"1.0"`, `hub_id`,
  `hub_fingerprint:"sha256:<hex>"`, `session_id`, `limits` (effective provisional limits),
  `capabilities`.
- `heartbeat` (node→Hub): `type:"heartbeat"`, `session_id`, `node_time`, `last_revision`,
  `collector_role` (`leader|follower`), `state_summary` (`ok|stale|unknown`).
  `heartbeat_ack` (Hub→node): `type:"heartbeat_ack"`, `hub_time`, `revocation_epoch`.
- `snapshot` (node→Hub): `type:"snapshot"`, `session_id`, `revision` (monotonic int), `read_at`,
  `sections:{kanban:{...FleetWatch envelope...}, agents:{...envelope...}}`; allowlist-filtered,
  redacted, summary only, ≤64 KiB. No message bodies/comments/events/search results.
- `snapshot_delta` (node→Hub): `type:"snapshot_delta"`, `session_id`, `base_revision`,
  `revision`, `sections`, `removed:[...]`; applied only when `base_revision` matches stored
  revision, else rejected/ignored and full snapshot requested; no history bodies.
- `snapshot_ack` (Hub→node): `type:"snapshot_ack"`, `revision`, `accepted:bool`,
  `request_full:bool` (mismatch ⇒ true; node resends full snapshot).
- `request` (Hub→node): `type:"request"`, `request_id` (opaque UUID-like, unique),
  `kind` (fixed enum below), `params` (kind-specific: board slug, profile, session_id/task_id,
  query, filters), `page:{cursor|null, limit}`, `budget_bytes`, `deadline_s`.
  Allowed `kind`: `task_detail`, `task_comments`, `task_events`, `sessions_list`,
  `session_messages`, `session_search`, `session_relations` (plus future capability-gated
  kinds). No shell/command/path/URL/upload/write kinds.
- `response` (node→Hub): `type:"response"`, `request_id`, `state`
  (`ok|stale|unreachable|empty|unknown`), `code` (null for `ok`/`empty`, one `E_*` otherwise),
  `reason`, `value`, `read_at`, `next_cursor` (opaque keyset cursor or null), `has_more`,
  `truncated`, `redaction` metadata, `bytes` used. Denied/prohibited targets use no-oracle
  `E_NOT_FOUND`/`unknown` shape; expired requests return `E_REQUEST_EXPIRED` or are dropped.
- `cancel` (Hub→node): `type:"cancel"`, `request_id`, `reason`; node stops bounded work and
  drops late response; late responses to unknown/cancelled ids rejected/deduplicated.
- `revocation_notice` (Hub→node): `type:"revocation_notice"`, `revocation_epoch`,
  `target_kind`, `target_id`; informational only — Hub always enforces on requests.
- `error` (either direction): `type:"error"`, `request_id` (nullable), `code`, `reason`,
  `retryable`; text never includes tokens/keys/bodies/paths.

## 4. Error and status codes

| Code | HTTP | Meaning / retry |
|---|---|---|
| `E_AUTH_DENIED` | 401 | Missing/bad signature/credential; no auto-retry (5min auth backoff) |
| `E_REVOKED` | 403 | Credential/node/scope revoked; terminal until re-enrollment |
| `E_INVITE_INVALID` | 400 | Unknown/malformed/hash mismatch invite; terminal for that invite |
| `E_INVITE_EXPIRED` | 410 | TTL elapsed; terminal |
| `E_INVITE_USED` | 409 | Single-use consumed; terminal |
| `E_NODE_KEY_COLLISION` | 409 | `node_key` collision/ambiguous clone; fail-closed, no merge |
| `E_HUB_FINGERPRINT_MISMATCH` | 400 | Node refused Hub identity mismatch |
| `E_REPLAY` | 401 | Nonce reused, timestamp outside ±120s, or non-monotonic seq |
| `E_PROTOCOL_UNSUPPORTED` | 400 | No common protocol major/minor |
| `E_VERSION_UNSUPPORTED` | 426 | Client/node version outside supported range |
| `E_SCHEMA_MISMATCH` | 422 | Malformed/unsupported schema; local data unreadable |
| `E_ALLOWLIST_DENIED` | 403 | Policy denial where existence need not be hidden |
| `E_NOT_FOUND` | 404 | No-oracle denial or unavailable target (existing shape) |
| `E_BUDGET_EXCEEDED` | 413 | Body/page/budget cap exceeded |
| `E_BODY_TOO_LARGE` | 413 | Oversized message/body |
| `E_RATE_LIMITED` | 429 | Consumer/per-node rate quota; retry after backoff |
| `E_REQUEST_UNKNOWN` | 404 | Unknown `request_id`/kind; no work |
| `E_REQUEST_EXPIRED` | 410 | Request TTL (20s) elapsed |
| `E_QUEUE_FULL` | 503 | Hub pending-request queue cap (64) reached; retryable |
| `E_POLICY_UNAVAILABLE` | 503 | Node config/allowlist unavailable; retryable |
| `E_FEDERATION_DISABLED` | local/doctor | `cryptography` extra absent or federation off |
| `E_TRANSPORT_TIMEOUT` / `E_TRANSPORT_REFUSED` | — | Existing envelope codes; unreachable/backoff |

## 5. Node state machine (Hub display)

- `enrolling`: invite validated, join proof/credential pending. → `connected` on successful
  `hello_ack` + first valid heartbeat; → `revoked`/`incompatible` on rejection.
- `connected`: authenticated, heartbeat/session fresh (≤90s). → `stale` after 90s without
  heartbeat; → `revoked` on revocation; → `incompatible` on protocol failure.
- `stale`: 90s < silence ≤180s; last-good kept. → `connected` on fresh authenticated
  heartbeat/snapshot; → `unreachable` at >180s; → `revoked`.
- `unreachable`: >180s silence or transport failure; last-good shown with `last_good_at`/age
  (`unreachable` envelope, never `empty` or stopped worker). → `connected` on reconnect+auth
  with fresh evidence; → `revoked`.
- `revoked`: terminal; no auto-reconnect/re-enroll; `unknown` envelope + `E_REVOKED`. → only a
  new invite + explicit owner action returns to `enrolling`.
- `incompatible`: protocol/version unsupported; `unknown` envelope + coded reason. → new
  compatible `hello` (or re-enrollment after upgrade) → `connected`/`enrolling`; owner approval
  needed for upgrade.

## 6. Provisional numeric limits (table-free; rationale + owner approval at install)

All values are **provisional; real-host values need owner approval at install**. Tests validate
each in synthetic loopback with fake clocks.

- **Long-poll wait 25s** — fits through Serve without assuming undocumented proxy timeouts and
  gives ≤25s downstream revocation/delivery; retry tolerates one failed cycle.
- **Request timeout 10s connect / 35s read** — 35s covers 25s poll plus 10s margin; short enough
  to detect failure and keep loops bounded.
- **Heartbeat 30s** — three heartbeats per stale window; low overhead, tolerant of one missed
  poll.
- **Node stale after 90s without heartbeat; unreachable after 180s** — 3×/6× heartbeat; avoids
  flapping while bounding stale-age display.
- **Reconnect backoff 1s doubling to 60s with full jitter; auth failure backoff 5min** —
  fast recovery after restart, bounded retry load; auth failures are unlikely to self-heal and
  should not hammer the Hub.
- **Clock skew window ±120s; nonce cache 10min** — accommodates modest clock skew; nonce cache
  must exceed the acceptance window so a request cannot be replayed after leaving the window.
- **Invite TTL 15min** — short enough for out-of-band delivery window, long enough for setup;
  single-use + `node_key` + fingerprint binding limit theft.
- **Credential rotation 90d with 24h overlap** — periodic key hygiene without dropping an
  in-flight session; overlap covers reconnect/downtime.
- **Revocation takes effect within one poll (≤25s) and immediately on next request at Hub** —
  Hub enforces synchronously; node learns by next poll/error without relying on push.
- **Summary snapshot ≤64 KiB** — bounded periodic metadata payload; keeps Hub storage/memory and
  poll overhead small; on-demand content separate.
- **On-demand page ≤256 KiB, ≤200 items/page** — matches existing envelope/budget ceilings,
  bounds single response work and memory; paging keeps sessions/events usable.
- **Per-node pending request queue ≤64, request TTL 20s** — bounds Hub→node work and stale
  requests; 20s < 35s read timeout so expired requests are not executed late.
- **Hub snapshot TTL 24h** — keeps useful last-good for outage display without unbounded
  history retention; stale markers computed on read.
- **Hub audit metadata-only 30d** — enough incident review, bounded disk, no bodies/secrets.
- **Hub max nodes 16 initially** — matches small owner fleet; bounds registry/quota checks.
- **Per-consumer rate limit 30 req/min** — bounds on-demand detail load per Hermes consumer;
  summary reads/hub_* overhead bounded; tunable by owner.

## 7. Compatibility rules

- `protocol_version` is major.minor (`1.0`); `schema_version` is envelope schema (1).
  `hello` advertises `[min,max]` range; negotiated version echoed; no common version ⇒
  `E_PROTOCOL_UNSUPPORTED`, no downgrade guessing.
- Additive optional fields are ignored by old peers; unknown fields never fail parsing.
  Unknown message `type` and unknown request `kind` are rejected with coded error. Enum/capability
  extensions are capability-gated; breaking changes require a new protocol major + owner
  approval. Hub never pushes code; node never auto-updates. Existing envelope `schema_version`
  rules (DESIGN §8) continue.
- Capabilities v1: `snapshot_delta`, `on_demand_detail`, `continuation`, `session_search`,
  `session_relations`; a node only advertises what is implemented and locally allowlisted.
- Protocol/version mismatch is shown as `incompatible`, never as empty.

## 8. Config keys (future; defaults safe)

- Node: `federation.enabled=false`, `federation.hub_url`, `federation.hub_id`,
  `federation.hub_fingerprint`, `federation.node_config_path`, `federation.identity_path`
  (FleetWatch-owned 0600, not `plugin-data`), `federation.export.boards.include=[]`,
  `federation.export.sessions.allow_profiles=[]`, `federation.export.kinds=[]`,
  `federation.budgets.*`, `federation.backoff.*` (provisional values above). Absent
  `cryptography` extra ⇒ disabled + doctor `E_FEDERATION_DISABLED`.
- Hub: `hub.data_dir`, `hub.listen` (127.0.0.1 behind Serve or tailnet IP direct),
  `hub.hub_id`, `hub.max_nodes=16`, `hub.snapshot_ttl_s=86400`, `hub.audit_retention_days=30`,
  `hub.consumers[].{id, token_hash, scopes:{nodes,boards,profiles,max_detail,kinds},
  rate_limit_per_min=30}`. Consumer scopes only narrow node allowlists.

## 9. Contract test list (M5b must implement; synthetic loopback + fake clocks only)

1. Schema tests both directions: valid fixtures accept; missing required/unknown `type`/unknown
   `kind`/malformed JSON reject with coded error; unknown optional fields ignored.
2. Auth: canonical string matches header fields; valid Ed25519 verifies; tampering any of
   method/path/body/ts/nonce/node_id/key_id/seq fails `E_AUTH_DENIED`; body-hash mismatch fails;
   missing `cryptography` disables federation with doctor `E_FEDERATION_DISABLED`, core/plugin
   imports stay stdlib-only and Hermes unaffected.
3. Replay/clock: `ts` outside ±120s rejected; nonce reuse within 10min rejected; seq replay or
   non-monotonic rejected; new hello resets session seq; nonce expiry at 10min fake clock.
4. Invite: hash-only storage (plaintext absent from DB/logs); single-use second use `E_INVITE_USED`;
   TTL 15min fake clock `E_INVITE_EXPIRED`; bound `node_key`/fingerprint mismatch rejected;
   `node_key` collision/ambiguous clone rejected fail-closed `E_NODE_KEY_COLLISION`, no merge;
   join proof invalid rejected; secrets never issued in tests (synthetic keys only).
5. Rotation/revocation: 90d rotation with 24h overlap works; old credential stops after overlap;
   revocation immediately rejects next Hub request and node observes within one 25s poll;
   node stops auto-retry with 5min auth backoff; revoked state terminal.
6. Poll/heartbeat/backoff: 25s long-poll hold (fake clock), 10s connect/35s read deadlines,
   30s heartbeat, stale at 90s, unreachable at 180s; disconnect retries with 1s→60s full jitter
   (seeded deterministic test); tolerate one failed cycle.
7. Limits: snapshot >64 KiB rejected/truncated with coded error; page >256 KiB or >200 items
   paginates/truncates; pending queue 64 rejects with `E_QUEUE_FULL`; request TTL 20s
   `E_REQUEST_EXPIRED`; max nodes 16 rejects enrollment; consumer 30 req/min `E_RATE_LIMITED`;
   snapshot TTL 24h stale marker; audit retention 30d metadata only.
8. Allowlist/redaction/read-only: empty default exports nothing (`unknown`, never `empty`);
   summary snapshot excludes bodies/comments/events/search; on-demand kinds only; consumer scope
   cannot widen node allowlist and denied target is no-oracle; redaction before serialization;
   no shell/writes; `state.db`/`kanban.db` opened read-only; Hub persists no full-text.
9. Fail-open/compat: Hub down/auth failure leaves local plugin/CLI/Hermes behavior unchanged,
   no blocking/agent turns/LLM calls, bounded queue drops oldest/stale-marked; existing 18 tool
   golden tests and single-collector lock tests unchanged; node opens no FleetWatch listening
   socket.
10. State machine/envelopes: enrolling→connected→stale→unreachable→revoked/incompatible
    transitions with fake clocks; unreachable/stale distinct from stopped and empty; `empty`
    only on successful zero-row read with `code:null`; `last_good_at`/age preserved.
11. Hermes schema fixtures: v0.23.6 sessions schema 34 (no `project_id`) and v1.0.2 schema 35
    (with `project_id`); Kanban `tasks.scheduled_until` absent and present; core readers detect
    and parse both without writes/migrations.
12. Transport/tailnet non-tests: no real Tailscale/network in CI; M5d owner checklist owns the
    through-Serve 25s poll test, certificate renewal, Funnel status, grants/tests and whois
    checks.
