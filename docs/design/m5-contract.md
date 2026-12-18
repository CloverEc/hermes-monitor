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
  - `GET /v1/poll?wait_s=25` — signed long-poll (bodyless; `session_id` and `seq` travel in the
    `Authorization` header); held ≤25s; returns at most one signed Hub→node message
    (`request`, `cancel`, `snapshot_ack`, `revocation_notice`) or a signed HTTP 204 when idle.
  - `POST /v1/messages` — signed; node→Hub `snapshot`, `snapshot_delta`, `response`, `error`.
  - `POST /v1/cancel` — signed; Hub→node cancellation by `request_id`.
- Hub never dials nodes; FleetWatch opens no listening socket on nodes.

## 2. Authentication header and signing

Node requests (`hello`/`heartbeat`/`poll`/`messages`/`cancel`) carry exactly these three
headers (wrapped here for readability only; the `Authorization` value is one line):

```
Authorization: FleetWatch-Ed25519 credential_id="<credential_id>",node_key="<32-lower-hex>",session_id="<id-or->",ts="<unix_seconds>",nonce="<32-lower-hex>",seq="<int>",sig="<base64url>"
X-FleetWatch-Body-SHA256: <64-lower-hex sha256 of raw body bytes>
X-FleetWatch-Protocol: 1.0
```

- `Authorization` is a single header line: scheme `FleetWatch-Ed25519`, then comma-separated
  `name="value"` pairs in the fixed order shown, **no spaces**. Every value is double-quoted
  and restricted to ASCII letters, digits, `-`, `_`, `.` or base64url characters (no escaping
  needed). `session_id` is `-` only on `hello` (no session exists yet); `node_key` is the
  FM-39 `node_key` (= `install_id`, 32 lower-hex) — **not** the composite `node_id` string of
  DESIGN.md §3.1.
- `sig` is unpadded base64url (no `=`), Ed25519 over the UTF-8 canonical string
  (newline-separated, exactly these 10 lines, LF `\n`, no trailing newline):
  `FLEETWATCH-ED25519-V1`, `METHOD`, `PATH` (exact request target including query as sent),
  `TS`, `NONCE`, `BODY_SHA256_HEX`, `NODE_KEY` (`node_key`), `KEY_ID` (`credential_id`),
  `SESSION_ID` (`session_id` header value; `-` for `hello`), `SEQ` (decimal string).
- Hub verifies signature, recomputes `sha256(raw_body_bytes)` from raw bytes and uses **that
  recomputed value** as `BODY_SHA256_HEX` in the canonical string (empty body ⇒ sha256 of
  empty bytes); the `X-FleetWatch-Body-SHA256` header is advisory and MUST equal the
  recomputed value (mismatch ⇒ `E_AUTH_DENIED`). Hub requires `|now_ts - ts| ≤ 120s`,
  atomically inserts `(credential_id, node_key, nonce)` into a 10-minute nonce cache
  (conditional insert; 0 affected rows / collision ⇒ `E_REPLAY`), requires `seq` strictly
  greater than the last accepted value for that `session_id` (`E_REPLAY`), and checks
  revocation on every request.
- **Session and `seq` scope:** `seq` is tracked per `session_id`. `hello` is sent with
  `session_id="-"` and `seq=1`; a successful `hello` issues a fresh random `session_id` in
  the signed `hello_ack`. Every later signed request in that session carries the issued
  `session_id` in the `Authorization` header (including the bodyless `GET /v1/poll`) and a
  `seq` strictly greater than the last accepted value for that session. The Hub keeps one
  active session per credential: a new `hello` (`seq=1`, new nonce) atomically supersedes
  and discards any prior session for that credential, resetting the seq counter for the new
  session. Late requests carrying a superseded/unknown `session_id` receive
  `E_SESSION_UNKNOWN` (not `E_REPLAY`); the node drops that session and sends a fresh
  `hello`. Reconnect always starts a new session with `seq=1`, so reconnect never causes a
  false `E_REPLAY`.
- **Request serialization:** the node serializes all signed requests per credential through
  one outbound queue with atomic `seq` allocation; `poll` and POSTs share the session seq
  space and there are no concurrent signed requests (a 25s poll may delay the next heartbeat
  by at most 25s, well inside the 90s stale window). The Hub may therefore enforce strict
  monotonic `seq` per session without reordering tolerance (review P2-7).
- **Join proof** (no long-lived credential yet): body carries `invite_token` (hashed at Hub),
  `node_key`, `home_rel`, `public_key` (Ed25519), attributes, `ts`, `nonce`, and `proof` =
  Ed25519 signature by the new key over `FLEETWATCH-JOIN-V1\n` + `sha256(invite_token)` +
  `\n` + `hub_fingerprint` + `\n` + `node_key` + `\n` + `home_rel` + `\n` + `public_key` +
  `\n` + `ts` + `\n` + `nonce`. Encoding rules mirror the request string: UTF-8, LF-separated,
  no trailing newline; `sha256(invite_token)` is 64 lower-hex; `public_key` is unpadded
  base64url of the raw 32-byte Ed25519 public key; `hub_fingerprint` is the wire form
  `sha256:<64-lower-hex>`.
- **Join replay protection:** although `POST /v1/join` carries no `Authorization` header, the
  Hub validates `|now_ts - ts| ≤ 120s` and atomically inserts `(node_key, nonce)` into the
  10-minute nonce cache (collision ⇒ `E_REPLAY`). Invite consumption is a single atomic
  compare-and-set, never a read-then-write:
  `UPDATE invites SET state='used', used_at=:now WHERE invite_hash=:h AND state='open'`;
  affected rows must be 1 (0 ⇒ `E_INVITE_USED`). `POST /v1/join` is also rate-limited per
  source (§6).
- **Hub→node signing (both directions end-to-end):** the Hub has an Ed25519 keypair with
  stable `hub_id`; `hub_fingerprint = "sha256:<64-lower-hex sha256 of the raw 32-byte Hub
  Ed25519 public key>"`. The invite carries this fingerprint and the node pins it out of
  band at join. `join_ack` and `hello_ack` carry `hub_public_key` (unpadded base64url raw 32
  bytes) and `hub_fingerprint` inside the signed body; the node checks
  `sha256(hub_public_key)` matches the pinned fingerprint (`E_HUB_FINGERPRINT_MISMATCH`
  otherwise) and stores the key. **Every** Hub→node HTTP response to `/v1/join`, `/v1/hello`,
  `/v1/heartbeat`, `/v1/poll`, `/v1/messages`, `/v1/cancel` — including `join_ack`,
  `hello_ack`, `heartbeat_ack`, `snapshot_ack`, poll-delivered `request`/`cancel`/
  `revocation_notice`, signed `error` bodies, and the signed empty-body HTTP 204 idle poll —
  carries one header line:

```
X-FleetWatch-Hub-Sig: hub_id="<hub_id>",node_key="<32-lower-hex>",session_id="<id-or->",hub_seq="<int>",sig="<base64url>"
```

  Same no-space/comma/double-quote rules as `Authorization`. `session_id` is `-` for
  `join_ack`, the newly issued id for `hello_ack`, and the request's `session_id` for all
  responses in an established session. `hub_seq` is a decimal integer strictly increasing
  per `(hub_id, node_key)`, persisted at the Hub, starting at 1 on `join_ack`; it never
  resets on reconnect or session change, and every signed response consumes the next value.
  The Hub's canonical signing string is 10 lines (UTF-8, LF, no trailing newline):
  `FLEETWATCH-HUB-ED25519-V1`, `STATUS` (decimal HTTP status), `METHOD` (request method),
  `PATH` (exact request target including query as sent), `NODE_KEY` (target `node_key`),
  `SESSION_ID`, `PROTOCOL_VERSION` (negotiated version actually served; Hub's current
  `1.0` for `join_ack`), `HUB_SEQ`, `BODY_SHA256_HEX` (sha256 of raw response body bytes;
  empty ⇒ sha256 of empty bytes), `HUB_ID`. `sig` is unpadded base64url Ed25519 by the Hub
  private key over that string. The node verifies before processing: status/method/path
  match the request it sent, recomputed body hash matches, `session_id` matches, `hub_seq`
  is strictly greater than the highest `hub_seq` it has persisted for this Hub/`node_key`
  (persisted in the node identity path; updated only after full acceptance), and the
  signature verifies against the pinned Hub public key. Any failure ⇒ discard the
  response/message, execute no `request`/`cancel`, and reconnect with backoff (audit
  metadata-only). Version-downgrade protection: `hello_ack.protocol_version` is covered by
  the signed body and the signed `PROTOCOL_VERSION` line; the node accepts only a version
  within its advertised `protocol_versions` range that matches both, and rejects a mismatch
  as verification failure.
- Consumer auth for the Hub read surface (`hub_*` tools on the existing MCP and CLI) is the
  existing MCP bearer mechanism: `Authorization: Bearer <consumer_token>` (stored hashed at
  Hub) mapped to a consumer scope; consumer tokens never authenticate node endpoints and node
  keys never authorize consumer tools.
- Signing keys never leave the node; Hub never sends private keys or credentials' secrets.

## 3. Message schemas (required fields; unknown fields ignored)

All Hub→node responses and poll-delivered messages are signed per §2 (`X-FleetWatch-Hub-Sig`);
`session_id` in an established-session request body must equal the `session_id` in the
`Authorization` header (mismatch ⇒ `E_AUTH_DENIED`).

- `join_ack` (Hub→node): `type:"join_ack"`, `credential_id`, `hub_id`, `hub_public_key`,
  `hub_fingerprint:"sha256:<hex>"`, `protocol_version:"1.0"`, `limits`.
- `hello` (node→Hub): `type:"hello"`, `protocol_versions:["1.0","1.0"]` (min, max; initially
  both `1.0`), `schema_version:1`, `node_key`, `node_key_scope:{node_key, home}`,
  `home_rel`, `hostname`, `hermes_version`, `fleetwatch_version`, `capabilities:[...]`,
  `seq:1`.
  `hello_ack` (Hub→node): `type:"hello_ack"`, `protocol_version:"1.0"` (the Hub-selected
  negotiated version within the node's advertised `protocol_versions` range), `hub_id`,
  `hub_public_key`, `hub_fingerprint:"sha256:<hex>"`, `session_id`, `limits` (effective
  provisional limits), `capabilities`.
- `heartbeat` (node→Hub): `type:"heartbeat"`, `session_id`, `node_time`, `last_revision`,
  `collector_role` (`leader|follower`), `state_summary` (`ok|stale|unknown`).
  `heartbeat_ack` (Hub→node): `type:"heartbeat_ack"`, `hub_time`, `revocation_epoch`.
- `snapshot` (node→Hub): `type:"snapshot"`, `session_id`, `revision` (monotonic int), `read_at`,
  `sections:{kanban:{...FleetWatch envelope...}, agents:{...envelope...}}`; allowlist-filtered,
  redacted, summary only, ≤64 KiB. No message bodies/comments/events/search results.
- `snapshot_delta` (node→Hub): `type:"snapshot_delta"`, `session_id`, `base_revision`,
  `revision`, `sections`, `removed:[...]`; ≤64 KiB (inherits snapshot bound; oversize ⇒ Hub
  requests full snapshot). Applied only when `base_revision` matches stored revision; else the
  Hub acknowledges with `snapshot_ack.accepted:false, request_full:true` (no error code;
  delta is advisory) and the node resends a full snapshot. No history bodies.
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
| `E_AUTH_DENIED` | 401 | Missing/bad signature, credential, or body-hash mismatch; no auto-retry (5min auth backoff) |
| `E_SESSION_UNKNOWN` | 409 | Unknown or superseded `session_id` (new `hello` supersede or Hub restart); node drops session and re-hellos immediately (no auth backoff) |
| `E_REVOKED` | 403 | Credential/node/scope revoked; terminal until re-enrollment |
| `E_INVITE_INVALID` | 400 | Unknown/malformed/hash mismatch invite; terminal for that invite |
| `E_INVITE_EXPIRED` | 410 | TTL elapsed; terminal |
| `E_INVITE_USED` | 409 | Single-use consumed; terminal |
| `E_NODE_KEY_COLLISION` | 409 | `node_key` collision/ambiguous clone; fail-closed, no merge |
| `E_HUB_FINGERPRINT_MISMATCH` | 400 | Node refused Hub identity mismatch |
| `E_REPLAY` | 401 | Nonce reused (request or join), timestamp outside ±120s, or non-monotonic seq for the session |
| `E_PROTOCOL_UNSUPPORTED` | 400 | No common protocol major/minor |
| `E_VERSION_UNSUPPORTED` | 426 | Client/node version outside supported range |
| `E_SCHEMA_MISMATCH` | 422 | Malformed/unsupported schema; local data unreadable |
| `E_ALLOWLIST_DENIED` | 403 | Policy denial where existence need not be hidden; consumer scope/detail-level violation (`reason: "consumer scope does not permit <kind>"`; board summary is already visible, so no oracle concern) |
| `E_NOT_FOUND` | 404 | No-oracle denial or unavailable target (existing shape) |
| `E_BUDGET_EXCEEDED` | 413 | Body/page/budget cap exceeded |
| `E_BODY_TOO_LARGE` | 413 | Oversized message/body |
| `E_RATE_LIMITED` | 429 | Consumer rate (30/min), per-source join attempts (5/min), or concurrent poll (>1 per credential); retry after backoff |
| `E_REQUEST_UNKNOWN` | 404 | Unknown `request_id`/kind; no work |
| `E_REQUEST_EXPIRED` | 410 | Request TTL (20s) elapsed |
| `E_QUEUE_FULL` | 503 | Hub pending-request queue cap (64) reached; retryable |
| `E_POLICY_UNAVAILABLE` | 503 | Node config/allowlist unavailable; retryable |
| `E_FEDERATION_DISABLED` | local/doctor | `cryptography` extra absent or federation off |
| `E_TRANSPORT_TIMEOUT` / `E_TRANSPORT_REFUSED` | — | Existing envelope codes; unreachable/backoff |

## 5. Node state machine (Hub display)

- `enrolling`: invite validated, join proof/credential pending. → `connected` on successful
  `hello_ack` + first valid heartbeat; → `unreachable` if no valid `hello` completes within
  15min of invite validation (join-without-hello timeout; pending enrollment state cleaned up
  and audited, a new invite is required); → `revoked`/`incompatible` on rejection.
- `connected`: authenticated, heartbeat/session fresh (≤90s). → `stale` after 90s without
  heartbeat; → `revoked` on revocation; → `incompatible` on protocol failure.
- `stale`: 90s < silence ≤180s; last-good kept. → `connected` on fresh authenticated
  heartbeat/snapshot; → `unreachable` at >180s; → `revoked`; → `incompatible` when a
  reconnect `hello` advertises no common protocol version.
- `unreachable`: >180s silence or transport failure; last-good shown with `last_good_at`/age
  (`unreachable` envelope, never `empty` or stopped worker). → `connected` on reconnect+auth
  with fresh evidence; → `revoked`; → `incompatible` when a reconnect `hello` advertises no
  common protocol version.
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
- **Join rate limit ≤5 attempts/min per tailnet source identity** — `POST /v1/join` is
  unauthenticated and pre-credential; a per-source cap (Tailscale `whois` peer or source IP;
  source identity is advisory rate-limit key only, never authentication) bounds invite-hash/
  DB lookup abuse by a compromised tagged node; beyond quota ⇒ `E_RATE_LIMITED` (429).
- **Concurrent in-flight polls ≤1 per credential** — additional concurrent poll ⇒
  `E_RATE_LIMITED` (429); pairs with the single serialized outbound request queue (§2).

## 7. Compatibility rules

- `protocol_version` is major.minor (`1.0`); `schema_version` is envelope schema (1).
  `hello` advertises a `protocol_versions:[min,max]` range (initially `["1.0","1.0"]`);
  `hello_ack.protocol_version` is the single Hub-selected version within that range. The
  selected version is inside the signed `hello_ack` body and the signed `PROTOCOL_VERSION`
  canonical line (§2), so an intermediary cannot downgrade it below the node's advertised
  minimum; the node rejects a mismatch. No common version ⇒ `E_PROTOCOL_UNSUPPORTED`, no
  downgrade guessing.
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
2. Auth: node canonical string matches header fields (`session_id` included, `-` for hello);
   valid Ed25519 verifies; tampering any of method/path/body/ts/nonce/node_key/credential_id/
   session_id/seq fails `E_AUTH_DENIED`; body-hash recompute is authoritative and header
   mismatch fails; Hub signature (`X-FleetWatch-Hub-Sig`) verifies on every Hub→node response
   (join_ack, hello_ack, heartbeat_ack, snapshot_ack, poll request/cancel/revocation_notice,
   errors, 204); tampering any of status/method/path/node_key/session_id/protocol_version/
   hub_seq/body/hub_id ⇒ node discards and reconnects; join_ack key must match pinned
   fingerprint; missing `cryptography` disables federation with doctor
   `E_FEDERATION_DISABLED`, core/plugin imports stay stdlib-only and Hermes unaffected.
3. Replay/clock: `ts` outside ±120s rejected; nonce reuse within 10min rejected (atomic
   conditional insert: two concurrent identical nonces ⇒ exactly one accepted, other
   `E_REPLAY`); seq replay or non-monotonic rejected per session; new hello resets session seq
   and supersedes old session (late old-session requests ⇒ `E_SESSION_UNKNOWN`, node re-hellos
   without false `E_REPLAY`); join ts/nonce replay rejected `E_REPLAY`; nonce expiry at 10min
   fake clock; replayed/duplicate Hub `hub_seq` rejected at node.
4. Invite: hash-only storage (plaintext absent from DB/logs); single-use second use `E_INVITE_USED`;
   atomic invite CAS (two concurrent joins on one token ⇒ exactly one succeeds, other
   `E_INVITE_USED`); TTL 15min fake clock `E_INVITE_EXPIRED`; bound `node_key`/fingerprint
   mismatch rejected; `node_key` collision/ambiguous clone rejected fail-closed
   `E_NODE_KEY_COLLISION`, no merge; join proof invalid rejected; join proof encoding
   (lowercase hex, base64url key) verified against fixture; secrets never issued in tests
   (synthetic keys only).
5. Rotation/revocation: 90d rotation with 24h overlap works; old credential stops after overlap;
   revocation immediately rejects next Hub request and node observes within one 25s poll;
   node stops auto-retry with 5min auth backoff; revoked state terminal.
6. Poll/heartbeat/backoff: 25s long-poll hold, 10s connect/35s read deadlines, 30s heartbeat,
   stale at 90s, unreachable at 180s; disconnect retries with 1s→60s full jitter (seeded
   deterministic test); tolerate one failed cycle. **Fake-clock note:** the 25s long-poll hold
   is real wall-clock on the socket; the fake clock governs staleness/unreachable thresholds,
   invite/nonce TTLs and backoff, not the socket wait. To avoid waiting 25s real in CI, a
   fault-injection proxy may return immediately and assert the hold predicate was registered.
7. Limits: snapshot >64 KiB rejected/truncated with coded error; `snapshot_delta` >64 KiB
   acknowledged `request_full:true`; delta mismatch ⇒ `snapshot_ack.accepted:false,
   request_full:true` (no error); page >256 KiB or >200 items paginates/truncates; pending
   queue 64 rejects with `E_QUEUE_FULL`; request TTL 20s `E_REQUEST_EXPIRED`; max nodes 16
   rejects enrollment; consumer 30 req/min `E_RATE_LIMITED`; join >5 attempts/min/source
   `E_RATE_LIMITED`; second concurrent in-flight poll per credential `E_RATE_LIMITED`;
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
    transitions with fake clocks; enrolling→unreachable on 15min join-without-hello timeout;
    stale/unreachable→incompatible on reconnect hello with no common version;
    unreachable/stale distinct from stopped and empty; `empty`
    only on successful zero-row read with `code:null`; `last_good_at`/age preserved.
11. Hermes schema fixtures: v0.23.6 sessions schema 34 (no `project_id`) and v1.0.2 schema 35
    (with `project_id`); Kanban `tasks.scheduled_until` absent and present; core readers detect
    and parse both without writes/migrations.
12. Transport/tailnet non-tests: no real Tailscale/network in CI; M5d owner checklist owns the
    through-Serve 25s poll test, certificate renewal, Funnel status, grants/tests and whois
    checks.

## 10. Review resolution (REVIEW-M5A-CONTRACT-20261218)

Table-free mapping of review finding IDs to fixes in this revision (companion
`m5-hub-federation.md` updated where noted):

- **P1-1** Hub→node signing added in §2 (`X-FleetWatch-Hub-Sig`, Hub canonical string, pinned
  Hub key via fingerprint, monotonic `hub_seq`, signed `PROTOCOL_VERSION`); fed §4/§11 claims
  corrected; tests 2–3 extended.
- **P1-2** `session_id` added to `Authorization` header (bodyless poll included); `seq` scoped
  per session; new `hello` supersedes old session; reconnect always new session (no false
  `E_REPLAY`); `E_SESSION_UNKNOWN` added; tests 2–3 updated.
- **P2-1** `hello.protocol_versions:["1.0","1.0"]` range; `hello_ack.protocol_version` is
  selected value; §7 clarified.
- **P2-2** Join ts window + `(node_key, nonce)` cache in §2; test 3.
- **P2-3** Atomic invite compare-and-set SQL in §2 and fed §3; test 4.
- **P2-4** `***` artifact removed; `Authorization` format pinned (field order, quoting,
  no-space/delimiter).
- **P2-5** `node_id`/`NODE_ID` renamed to `node_key`/`NODE_KEY` in contract; explicit
  DESIGN.md §3.1 distinction note; fed goal 4 updated.
- **P2-6** State machine adds `enrolling→unreachable` (15min timeout) and
  `stale/unreachable→incompatible`; fed §3; test 10.
- **P2-7** Serialized single outbound request queue per credential, atomic seq, poll+POST
  share seq space (§2); test 3.
- **P2-8** Join per-source rate limit ≤5/min in §6 and error table; test 7.
- **P2-9** `E_SESSION_UNKNOWN` (409) in §4 with node re-hello behavior; tests 2–3.
- **P3-1** Federation doc header cites freeze commit `a1f3655`.
- **P3-2** `snapshot_delta` ≤64 KiB bound in §3; test 7.
- **P3-3** Join-proof encoding pinned in §2; test 4.
- **P3-4** Hub recomputes body hash as authoritative; header advisory, mismatch denied (§2).
- **P3-5** Consumer scope/detail violation mapped to `E_ALLOWLIST_DENIED` with reason (§4).
- **P3-6** Delta mismatch semantics fixed (`snapshot_ack.accepted:false, request_full:true`, no
  error) in §3; test 7.
- **P3-7** ≤1 concurrent poll per credential (§6, error table); test 7.
- **P3-8** "delegation relations" standardized to `session_relations (delegation graph)` in fed
  §1.1.6/§5/§11.1.
- **P3-9** Test 6 fake-clock/real-wall-clock note added.
- **P3-10** Nonce cache atomic conditional insert specified (§2); test 3.
- **P3-11** "no new listener" rephrased in fed §2 (no new MCP listener; separate Hub federation
  endpoint).
