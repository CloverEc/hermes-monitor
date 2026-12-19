# M5 Federation Wire Contract v1.1 Delta (M5c)

Status: **PROPOSED CONTRACT AMENDMENT — docs only** (owner-approved direction, Plan A;
pending `REVIEW-M5C-CONTRACT-20261219` before freeze and before M5b/M5c adoption).
Date: 2026-12-19 (JST).
Contract version: **1.1**. Protocol version: **1.1**.
Normative base: `docs/design/m5-contract.md` v1.0, frozen 2026-12-18 (JST).
Companion design (non-normative where it differs): `docs/design/m5-hub-federation.md`.

This document is an **additive** extension of the frozen v1.0 contract. It does not edit,
reinterpret, relax, or remove any v1.0 rule. Where this delta and v1.0 differ, v1.0 applies
to a session negotiated at `1.0`, and this delta applies only to a session/consumer
negotiated at `1.1`. Unless a section says otherwise, every v1.0 requirement (transport,
HTTP/1.1, TLS/Tailscale boundary, request signing, Ed25519 canonical string, body hash,
nonce/seq rules, replay protection, snapshot rules, rate limits, audit, read-only readers,
stdlib-only core/plugin, no real-host procedures) remains in force unchanged.

Scope of this amendment: M5c Hub query-surface contract gaps. It defines no implementation
on the `docs/m5c-contract-v1.1` branch and authorises no real network, real host, real
Hermes profile, credential/Tailscale change, or live MCP access. Owner approval
(`REVIEW-M5C-CONTRACT-20261219`) is still required before M5c may adopt these changes.

## 1. Owner decisions recorded (approved direction)

1. **Plan A**: bump the frozen contract explicitly to **v1.1**, additive over v1.0;
   v1.0 clients/nodes remain valid. v1.0 frozen text is never rewritten; it is marked
   extended/superseded-by only additively.
2. Add list kinds for boards, tasks, agents and workers, plus task/agent summary detail
   kinds and the session detail kind needed by the query surface.
3. Extend the state vocabulary additively: `unknown`, `stale`, `unreachable`, `empty`,
   and `stopped` (worker-stopped) remain strictly distinct; unavailable data is never
   represented as `empty`.
4. Version negotiation: Hub and node advertise `[1.0, 1.1]`, select the highest common
   version, fall back to `1.0`, and fail closed on no common version with a distinct error.
5. The existing 18 FleetWatch MCP tools stay unchanged; the only additive MCP parameter
   is the optional `node_key` (plus already-approved existing paging parameters). No
   `hub_*` tool family and no 19th tool.
6. stdio consumer authentication uses a **dedicated FleetWatch config file with mode
   `0600`**; no Hermes config, `auth.json`, `.env`, gateway, keychain, or OS credential
   discovery is permitted.
7. Continuation tokens are HMAC-authenticated and bound to consumer identity, node,
   profile, board and parameter-request scope, with expiry, key rotation, revocation and
   replay/tamper rejection; tests are mandatory.
8. No-oracle denials (denied == not found), redaction before serialization, allowlists,
   and fail-closed behaviour on revoked/disconnected nodes and consumers.

## 2. Changelog versus v1.0

| ID | Change | Additive? | v1.0 peer effect |
| --- | --- | --- | --- |
| C1 | Contract/protocol version `1.1`; advertised supported range `["1.0","1.1"]`; highest-common negotiation; explicit `1.0` fallback; `E_PROTOCOL_VERSION_MISMATCH`. | Yes | None. v1.0 peers keep negotiating `1.0` with `["1.0","1.0"]`. |
| C2 | New request kinds: `boards_list`, `tasks_list`, `agents_list`, `workers_list`, `task_summary`, `agent_summary`, `session_detail`. | Yes | v1.0 session `.v1.1` kinds are rejected `E_REQUEST_UNKNOWN`; v1.0's seven kinds are unchanged. |
| C3 | State vocabulary gains `stopped` (positive worker-stopped evidence); row-level `worker_state`; optional `live` flag and `last_good_at` rules. | Yes | v1.0 sessions never emit `stopped`; existing five states keep their v1.0 meaning. |
| C4 | Error codes: `E_PROTOCOL_VERSION_MISMATCH`, `E_CONSUMER_REVOKED`, `E_CURSOR_INVALID`, plus M5c local `E_FEDERATION_DISABLED` and `E_AUTH_CONFIG_INVALID` recorded. | Yes | Unknown codes on a v1.0 peer map as v1.0 already requires; no v1.0 code changes meaning. |
| C5 | Dedicated mode-`0600` stdio consumer-auth file on the Hub/consumer boundary. | Yes | Applies only to v1.1 stdio consumers; node wire auth is unchanged. |
| C6 | `fwq2` continuation tokens bound to consumer/node/profile/board/request scope with TTL, single-use JTI, keyring rotation and revocation. | Yes | Hub still accepts/wraps v1.0 node cursors for node sessions negotiated `1.0`; consumers must use `fwq2` on v1.1. |
| C7 | New-kind redaction/projection rules and fail-closed state composition; no full text in any new kind. | Yes | v1.0 snapshot/delta forbidden full-text keys unchanged. |
| C8 | Conformance checklist (v1.1 tests), minimal first slice and file-level plan. | Yes | v1.0 §9 tests remain mandatory in addition. |

Unchanged by v1.1: transport endpoints and HTTP/1.1 framing; `X-FleetWatch-Protocol`
signing line; Ed25519 node/hub signatures; body SHA-256 header; nonce/seq/replay rules;
join/hello/heartbeat/poll/messages semantics; decision that Hub never dials nodes; request
queue cap 64, request TTL 20 s, page cap 256 KiB / 200 items, snapshot cap 64 KiB / 24 h
TTL, heartbeat 30 s, stale 90 s, unreachable 180 s, node cap 16, consumer rate limit
30/min, join/hello/heartbeat rate limits, rotation 90 d/24 h overlap, audit 30 d; the
18-tool MCP inventory; default-off local behaviour; and the freeze rule.

## 3. Additive supersede map for frozen v1.0 sections

`m5-contract.md` remains the normative v1.0 text. The following table is the complete
list of additive relation points; no v1.0 paragraph is deleted or rewritten.

| v1.0 frozen section | v1.1 relation | Delta section |
| --- | --- | --- |
| §1 Transport | Unchanged; v1.1 uses the same endpoints, TLS boundary and headers. | §4 |
| §2 Auth/signing | Unchanged at the node wire; consumer stdio auth is added on the Hub consumer boundary only. | §4, §8 |
| §3 Schemas/messages | Extended additively for 1.1 sessions: `REQUEST_KINDS` adds seven kinds; `RESPONSE_STATES` adds `stopped`; optional fields added. v1.0 schema text remains authoritative for 1.0 sessions. | §4–§7 |
| §4 Error codes | Existing codes unchanged; new v1.1 codes added; no-oracle canonicalisation unchanged. | §7 |
| §5 State machine | Existing states/transitions unchanged; `stopped`, `incompatible` cause mapping and fail-closed composition clarified additively. | §6 |
| §6 Numeric limits | Existing caps unchanged; new-kind per-document caps, cursor TTL, token sizes and keyring rules added provisionally. | §5, §9 |
| §7 Compatibility rules | Extended by deterministic highest-common negotiation and explicit `1.0` fallback; fail closed on mismatch. | §4 |
| §8 Configuration/consumer scoping | Extended by consumer-auth file keys and v1.1 consumer scopes; node config schema otherwise unchanged. | §4, §8 |
| §9 Contract test list | Unchanged and still mandatory; v1.1 conformance checklist is added. | §10 |
| §10 Review resolutions | Unchanged; v1.1 review record is additive. | §11 |

The only edit made to the frozen v1.0 file is a pointer note immediately after its status
header naming this delta and the sections extended. That note changes no v1.0 semantics.

## 4. Version negotiation and compatibility (v1.1)

### 4.1 Version identifiers and supported set

- Valid version identifiers are the exact strings `"1.0"` and `"1.1"` (lexicographic and
  numeric order agree; no `1.10`, no vendor suffixes).
- A v1.1 implementation supports the contiguous finite set `["1.0","1.1"]`. It MAY be
  configured to a contiguous subrange of that set (for example `["1.0","1.0"]` to pin
  legacy), but MUST advertise only identifiers it implements. The default for a v1.1
  build is `["1.0","1.1"]`.
- Wire representation remains the v1.0 `protocol_versions` pair `[min, max]` (for example
  `["1.0","1.1"]`). An omitted `protocol_versions` is `["1.0","1.0"]` and is reserved for
  v1.0 peers. A malformed range, descending pair, unknown identifier, or non-list value
  is `E_SCHEMA_MISMATCH` (or the v1.0 error where v1.0 already specifies one).
- `PROTOCOL_VERSION` in the signed canonical string and `X-FleetWatch-Protocol` are the
  **negotiated** version for that message, never merely the implementation's highest.
- The v1.1 `hello_ack` carries an additive `protocol_versions` field with the Hub's full
  supported range next to the selected `protocol_version`, so the node can verify the
  Hub did not silently downgrade it.

### 4.2 Join negotiation

1. The node sends `POST /v1/join` with `X-FleetWatch-Protocol` set to the **lowest** version
   in its configured range (`1.0` by default for `["1.0","1.1"]`) and body
   `protocol_versions: [min, max]` (v1.1 nodes include it; omission means `["1.0","1.0"]`).
2. The Hub computes `join_version = highest_common(node_range, hub_range)`. Highest means
   the greatest identifier in the intersection, deterministically; there is no
   preference for Hub order or arrival order.
3. No intersection (for example node `["1.1","1.1"]`, Hub `["1.0","1.0"]`, or node
   `["1.0","1.0"]`, Hub `["1.1","1.1"]`) is rejected **fail closed** with
   `E_PROTOCOL_VERSION_MISMATCH` (HTTP 400, non-retryable). The node records
   `incompatible` and stops retrying; it MUST NOT fall back to an un-advertised version
   or to local answers.
4. On success, `join_ack.protocol_version` is the selected `join_version`; the signed
   Hub `PROTOCOL_VERSION` line and the Hub signature cover that selected value. A v1.1
   node rejects a `join_ack` whose selected version is outside its advertised range, is
   not the highest common it can compute from the Hub range when that range is known, or
   disagrees with the signed line; rejection is fail closed (`incompatible`, disconnect).
5. The join rate limit, invite proof, key pinning, `hub_seq` checks and replay rules are
   unchanged. A version mismatch consumes the invite exactly as any failed join does
   (single-use rule is not weakened).

### 4.3 Hello/session negotiation and fallback to 1.0

1. `POST /v1/hello` is signed with `session_id: "-"` as in v1.0 and carries the node's
   `protocol_versions` range. The header version MUST equal the join-negotiated version;
   a mismatch is `E_PROTOCOL_VERSION_MISMATCH` (fail closed, no session).
2. The Hub computes `session_version = highest_common(hello_range, hub_range)` and
   returns it as `hello_ack.protocol_version`, alongside the additive Hub
   `protocol_versions` range. It signs both with the negotiated version. If no common
   version exists the Hub returns `E_PROTOCOL_VERSION_MISMATCH`, marks the node
   `incompatible`, and emits no session.
3. The node verifies `session_version` equals the highest common of the signed Hub range
   and its own range and lies in both. If not, or if the signed `PROTOCOL_VERSION` line
   or status disagrees, the node must treat the peer as `incompatible`, persist that
   terminal condition and reconnect only with backoff — it must not accept a lower
   version silently.
4. **Fallback.** When both sides implement `["1.0","1.1"]` but one is configured to
   `["1.0","1.0"]`, highest-common selects `1.0`. A session negotiated at `1.0` behaves
   exactly like v1.0: only the seven v1.0 kinds, only the five v1.0 states, only v1.0
   fields are sent; v1.1 kinds are `E_REQUEST_UNKNOWN`; a v1.1 node MUST NOT emit
   `stopped`, `worker_state`, `fwq2`, or new-kind values on that session.
5. **Upgrading or downgrading a live session.** A session's version is fixed at
   `hello_ack`; it never changes in place. A node that wants a higher version must send
   a new `hello` (existing supersede/rate-limit rules apply), and the Hub applies the
   same highest-common rule. A version change is never silent.
6. **Header/session mismatch.** After `hello_ack`, every node request and every Hub
   response must carry `X-FleetWatch-Protocol` equal to `session_version`, and the signed
   `PROTOCOL_VERSION` line must equal it. A mismatch is `E_PROTOCOL_VERSION_MISMATCH`;
   the node discards the response/request and disconnects fail closed, exactly as v1.0
   requires for a signed protocol mismatch.

### 4.4 Compatibility rules for consumers and old peers

- A v1.0 Hub receiving a v1.1 node's `hello` with range `["1.0","1.1"]` compatibility
  evaluates its own `["1.0","1.0"]` and selects `1.0` through the existing
  `protocol_versions` compatibility check (old Hubs already read `[min,max]`). A v1.0
  Hub that cannot parse a v1.1-only value returns `E_PROTOCOL_UNSUPPORTED`; a v1.1 node
  maps `E_PROTOCOL_UNSUPPORTED` to the same terminal **`incompatible`** classification as
  `E_PROTOCOL_VERSION_MISMATCH`, never to `unknown`-as-empty and never to a local
  fallback. The two codes stay distinct on the wire from a v1.1 Hub
  (`E_PROTOCOL_VERSION_MISMATCH` = well-formed ranges with empty intersection;
  `E_PROTOCOL_UNSUPPORTED` = unrecognised/malformed protocol header or version not
  known to that Hub).
- A v1.0 node (range `["1.0","1.0"]`) joining a v1.1 Hub selects `1.0`; the Hub accepts
  its existing v1.0 messages unchanged and MUST NOT require v1.1 fields on that session.
  Additive optional fields (`live`, `last_good_at`, Hub `protocol_versions`) are ignored
  by v1.0 peers as v1.0's "unknown optional fields ignored" rule requires.
- An `incompatible` node is terminal until an owner changes configuration: the Hub
  returns `state:"unknown", code:"E_PROTOCOL_VERSION_MISMATCH"` (v1.1) or maps the old
  `E_PROTOCOL_UNSUPPORTED` to the same classification at the MCP boundary; value is
  `null`, never cached rows, never `empty`, never `stopped`. The transition is fail
  closed and does not retry in a tight loop.
- Consumers speaking to a v1.1 Hub do not negotiate independently: the Hub presents
  v1.1 kinds only when the consumer is authorised for them and the node session is
  `1.1`; otherwise a request for a v1.1 kind is `E_REQUEST_UNKNOWN` or an
  `E_PROTOCOL_VERSION_MISMATCH` envelope as specified in §6, never a silent v1.0
  downgrade of the same request.

## 5. v1.1 request kinds (additive to the frozen seven)

The frozen `REQUEST_KINDS` stay exactly as v1.0 defines. v1.1 adds seven kinds, valid
only on a session negotiated at `1.1`:

`boards_list`, `tasks_list`, `agents_list`, `workers_list`, `task_summary`,
`agent_summary`, `session_detail`.

### 5.1 Shared request, page and response rules

- Requests keep the v1.0 shape:
  `{"type":"request","request_id":"…","kind":"…","params":{…},"page":{"cursor":null,"limit":50},"budget_bytes":65536,"deadline_s":20}`.
  `page.cursor` is `null` for the first page or an opaque continuation value; for the
  consumer boundary it is a `fwq2` token (§9); between Hub and node it is the node's
  continuation cursor (v1.0 `fwq1` format on a `1.0` session, v1.1 node cursor on a
  `1.1` session). A caller never sees a raw node cursor.
- `page.limit` is an integer 1..200 (v1.0 `PAGE_MAX_ITEMS`); omitted means `50`.
  On the wire a value outside 1..200 is `E_SCHEMA_MISMATCH`. Existing MCP tools that
  accept larger local limits clamp to 200 before enqueue and report
  `truncated: true` and the effective limit; they never send an out-of-range wire value.
- `params` are kind-specific. Missing required fields or wrong JSON types return
  `E_SCHEMA_MISMATCH`; unknown extra fields in `params` are ignored for forward
  compatibility (v1.0 rule). No new kind accepts a filesystem path, home directory,
  database path, shell command, URL, or arbitrary SQL selector.
- All new kinds are read-only, reuse the node's existing core readers/document builders
  before redaction and projection, and never write, migrate, or open a database
  read-write. Redaction occurs before serialization and before size accounting.
- **Page caps** for every new list kind: at most 200 items per page and at most 64 KiB
  for the whole `value` document (a tighter provisional guard consistent with v1.0's
  256 KiB page ceiling; see `TASK_PAGE_BUDGET_BYTES = 65536` and the boards/detail
  64 KiB guards). If a page would exceed 64 KiB, rows are dropped from the tail, the
  response has `truncated: true`, `has_more: true`, a non-null `next_cursor`, the count
  of returned items in `count`, and `dropped` > 0 in the value's page metadata. A
  truncation that returns at least one row is not an error state and has `code: null`.
- The response envelope fields are the frozen v1.0 fields (`schema_version`, signal,
  value, state, code, reason, source, read_at, next_cursor, has_more, truncated) with the
  state additions in §6 and optional additive fields `live` and `last_good_at`. `source`
  on the wire is `node`/`hub/<node_key>` as v1.0, never a local path. `next_cursor` is
  `null` when `has_more` is false; when `has_more` is true it is a non-empty opaque
  cursor. A consumer-visible `next_cursor` on v1.1 is a `fwq2` token (§9).
- Output fields named below are the **exact** wire projection for the new kinds. Local
  fields not listed (`host`, `home`, `db_path`, `path`, `workspace`, `source` path,
  `tier`, database internals, raw SQLite rows) MUST NOT be sent. Timestamps are integer
  Unix seconds (UTC) or `null`; booleans are JSON booleans; counts are integers or
  `null` when not read (never `0` for an unread source).
- **Prohibited content in all new kinds:** task bodies, comment bodies, event payloads,
  session messages/transcripts, tool calls/results, search results, full-text excerpts,
  secrets, absolute paths, home-directory prefixes. Summary/detail kinds are metadata-only;
  full text remains reachable only through the existing v1.0 on-demand kinds
  (`task_detail`, `task_comments`, `task_events`, `session_messages`, `session_search`,
  `session_relations`), subject to their existing caps.
- String caps (provisional, applied after redaction): board slug and task/run/session
  ids ≤64 chars; task title ≤250 chars (`MAX_TITLE_CHARS`) with `title_chars` and
  `title_truncated`; session title ≤200; status/source/model/provider/reason/labels ≤80
  unless a tighter existing cap applies; `reason` is a canonical, path-free sentence
  ≤200 chars. Truncation is explicit and never silent.

### 5.2 `boards_list` — Kanban board inventory

Params: `{}` (no required fields; any unknown fields ignored).

Response `value` on a successful/partial list:

```json
{
  "count": 2,
  "dropped": 0,
  "boards": [
    {
      "board": "ops",
      "profile": "maint-lead",
      "state": "ok",
      "code": null,
      "reason": "",
      "task_count": 12,
      "counts_by_status": {"todo": 5, "in_progress": 2, "done": 5},
      "last_activity_at": 1766100000,
      "duplicate_homes": false
    },
    {
      "board": "research",
      "profile": "maint-lead",
      "state": "unreachable",
      "code": "E_UNAVAILABLE",
      "reason": "board could not be read",
      "task_count": null,
      "counts_by_status": null,
      "last_activity_at": null,
      "duplicate_homes": false
    }
  ]
}
```

- Rows are the node's allowlisted boards only (first home order for duplicate slugs,
  `duplicate_homes: true`, matching the existing board projection); no unallowlisted
  board is enumerated or named.
- A row's `state` is `ok`/`empty` for a completed read (`empty` only with
  `task_count: 0`, `counts_by_status` all-zero/empty, and `code: null`),
  `unreachable` when an existing board database is absent/unreadable
  (`E_NOT_FOUND`/`E_UNAVAILABLE`), or `unknown` for a local schema/parse/policy failure.
  An unread row MUST carry `task_count`, `counts_by_status` and `last_activity_at` as
  `null`, never `0`/`{}`/timestamp. The top-level `state` is the worst row state in the
  v1.0 precedence (`unreachable` > `unknown` > `stale` > `ok` > `empty`), with that
  row's canonical `code`/`reason`; readable rows remain present only if the whole
  document still fits 64 KiB, otherwise tail rows are dropped with `truncated: true`.
- If the node's board allowlist is empty, the response is **`unknown`** with canonical
  `E_NOT_FOUND` (reason `"not found"`), `value: null`, never `empty` and never an empty
  `boards` list claiming a successful read.
- Paging: ordered by board slug ascending (duplicate-first-home deterministic); cursor
  is a keyset over the last returned slug. `has_more` is true if more allowlisted rows
  exist or rows were dropped by the byte budget; `next_cursor` is then non-null.

### 5.3 `tasks_list` and `task_summary` — Kanban task list/summary

`tasks_list` params: `{"board": "<slug>"}` required; optional `"status": "<string>"`,
`"assignee": "<string>"` (exact values; a hidden/disallowed profile filter behaves as
never-match and returns the ordinary empty page with byte-identical shape/reason),
`"order": "asc"|"desc"` (default `desc` by last activity). No free-text search.

`value` on success:

```json
{
  "board": "ops",
  "count": 2,
  "dropped": 0,
  "tasks": [
    {
      "id": "T-101",
      "board": "ops",
      "profile": "maint-lead",
      "title": "Rotate the synthetic fixture key",
      "title_chars": 32,
      "has_title": true,
      "title_truncated": false,
      "status": "in_progress",
      "assignee": "maint-lead",
      "priority": 2,
      "labels": ["synthetic"],
      "created_at": 1766090000,
      "updated_at": 1766100000,
      "has_body": true,
      "body_chars": 412,
      "comment_count": 3,
      "event_count": 5,
      "parent_count": 0,
      "child_count": 1
    }
  ]
}
```

`task_summary` params: `{"board": "<slug>", "task_id": "<id>"}` required; returns a
single task object under `value: {"task": { …same task_summary fields… }}`, no body,
comment or event content. A known task returns `state:"ok"`; a missing/denied task,
board, or board alias returns the same `unknown`/`E_NOT_FOUND` (no-oracle). Zero-row
success on `tasks_list` is `empty` with `code: null`, `tasks: []`, `count: 0`,
`has_more: false`; an allowlisted board with no database is `unreachable`/`E_NOT_FOUND`,
not `empty`. Hidden-profile name cells are `null` (same shape as an unassigned cell).
Task rows are budget/materialised with the existing Kanban reader; a page truncated by
64 KiB or 200 items sets `truncated: true`, `has_more: true` and a valid cursor.
Ordering is stable last-activity descending with id tiebreak (or explicit `order`).

Field caps: `title` redacted then clipped to 250 with `title_chars` (post-redaction
length) and `title_truncated`; `labels` at most 16 entries × 64 chars; `status`,
`assignee`, `profile`, `id` ≤64/80 chars; `body_chars`, counts and timestamps are
integers or `null` if the underlying read could not provide them. `body_chars` is a
count only; no body text ever appears.

### 5.4 `agents_list` and `agent_summary` — durable agent inventory/summary

`agents_list` params: optional `"profile"` (string), `"since"`/`"until"` (integer Unix
seconds), `"state"` (array of at most 8 lifecycle labels), `"provider"`, `"model"`,
`"source"` (strings), `"include_usage"` (bool, default true), `"order"`
(`"asc"|"desc"`, default `desc`), and the common page. It reads the node's durable
`sessions` tables only; it is **not** a liveness probe: `live_state` is always `null`
with `why.live_state: "NA_NOT_EVALUATED"`, `lifecycle_basis: "durable_proxy"`, and an
unrecorded end yields `lifecycle:"unknown"` rather than a guess.

`value` on success:

```json
{
  "count": 1,
  "dropped": 0,
  "agents": [
    {
      "agent_id": "maint-lead|20261208_230545_a8f417c7",
      "profile": "maint-lead",
      "session_id": "20261208_230545_a8f417c7",
      "parent_session_id": null,
      "started_at": 1766090000,
      "ended_at": null,
      "last_activity_at": 1766100000,
      "last_activity_epoch_s": 1766100000.0,
      "end_reason": null,
      "end_reason_truncated": false,
      "lifecycle": "unknown",
      "lifecycle_basis": "durable_proxy",
      "live_state": null,
      "why": {"lifecycle": "NA_END_REASON_UNRECORDED", "live_state": "NA_NOT_EVALUATED"},
      "source": "cli",
      "model": "synthetic-model",
      "provider": "synthetic",
      "billing_mode": null,
      "message_count": 14,
      "tool_call_count": 4,
      "api_call_count": 3,
      "redactions": [],
      "warnings": [],
      "usage": null,
      "delegations": null
    }
  ]
}
```

`agent_summary` params: `{"profile": "<profile>", "session_id": "<session>"}` required;
returns `value: {"agent": { …same fields… }}`, metadata-only (no transcript, tool-call
arguments, or full end reason text beyond the redacted/clipped cap). `agent_id` on the
wire is `<profile>|<session_id>` (no host/node name); the Hub renders any node prefix
from its authenticated `node_key`, never from a node-supplied label. A single missing or
denied agent is `unknown`/`E_NOT_FOUND`; `agents_list` zero rows after a successful read
is `empty`/`code:null`; an unavailable/unreadable profile database is `unreachable` or
`unknown` with a coded reason, never `empty`.
`why` is a bounded string map (at most 8 entries, keys/values ≤80 chars, no paths).
`usage`/`delegations` are bounded numeric/string rollups from the existing usage reader
when `include_usage` is true and the data is available, otherwise `null` with an
`NA_*` marker in `why`; they never include prompts, outputs or tool content.
`live_state` MUST remain `null`; if a future source cannot prove liveness it says
`null`/`unknown`, never `"running"` or `"alive"`.

### 5.5 `workers_list` — claims and positive worker-stopped rows

Params: optional `"board"` (slug), `"profile"` (string), `"task_id"` (exact), `"run_id"`
(exact), `"include_stopped"` (bool, default false), plus common page. The existing
honesty rule is normative: a claim row proves a run was dispatched, **not** that a
worker process is alive; `worker_pid`, a heartbeat timestamp, and claim expiry are not
proof of life or death.

`value` on a readable list:

```json
{
  "count": 1,
  "dropped": 0,
  "boards": [
    {"board": "ops", "profile": "maint-lead", "state": "ok", "code": null, "reason": "",
     "claims": 1, "runs_total": 9, "runs_by_status": {"completed": 7, "crashed": 1, "running": 1},
     "last_claim_at": 1766100000, "duplicate_homes": false}
  ],
  "workers": [
    {
      "board": "ops",
      "profile": "maint-lead",
      "task_id": "T-101",
      "run_id": "run-9",
      "worker_state": "stopped",
      "liveness": null,
      "liveness_proven": false,
      "run_status": "completed",
      "claim_started_at": 1766090000,
      "ended_at": 1766099000,
      "stopped_at": 1766099000,
      "stop_evidence": {
        "kind": "durable_run_record",
        "run_status": "completed",
        "ended_at": 1766099000
      },
      "reason": null
    }
  ]
}
```

`worker_state` is a per-row additive enum, distinct from the envelope state:

| Row `worker_state` | Meaning and required evidence | Never inferred from |
| --- | --- | --- |
| `active_claim` | A durable open claim/run row exists (`liveness:"claim_open"`, `liveness_proven:false`, `live_state`/liveness never claimed). | A process being alive; PID or heartbeat. |
| `stopped` | Positive durable terminal record with a closed run status (`stopped`, `completed`, `failed`, `crashed`, `reclaimed`, or an explicitly recorded stop marker) **and** a non-null `ended_at`/`stopped_at`; `stop_evidence` populated; `worker_state:"stopped"`. | Silence, missing poll, expired claim, missing heartbeat, timeout, an unread board, or PID absence. |
| `unknown` | A claim/run row exists but its terminal state cannot be established from durable fields (including an open claim whose lease expired without a terminal record). | Treating it as stopped or empty. |
| `unavailable` | The row/board could not be read (shown on a board entry, never as a fabricated worker row with zero claims). | Treating it as zero/empty. |

Top-level `state:"stopped"` (new in v1.1) is emitted **only** for a target-specific
`workers_list` request (`task_id` or `run_id` supplied) where the latest matching
durable record is positively terminal `stopped` as defined above and no later open claim
for that target exists. It has `code:null`, `reason` describing the durable evidence,
`stop_evidence` populated, and `value` containing the stopped row. If the target has
only an open claim the response is `ok` with `active_claim`; if the target is missing or
denied it is `unknown`/`E_NOT_FOUND`; if the board is unreadable it is
`unreachable`/coded. An unfiltered list never uses top-level `stopped`: it is `ok` when
rows are returned, `empty` only after a completed zero-claim read with `code:null`, and
otherwise the coded non-ok state; stopped rows appear in it only when
`include_stopped:true`. A v1.0-negotiated session cannot emit `stopped` or
`worker_state`; a positive terminal record there is represented only by the existing
v1.0 `ok`/`empty` + row status fields (never a fabricated `empty` for a target miss).

`boards` entries mirror the boards projection: one per allowlisted board/home; an
unread board has `state:"unreachable"`/`"unknown"`, a code, and `claims:null`,
`runs_total:null`, `runs_by_status:null`, `last_claim_at:null` — never zero-valued
counts. A board that was read with no open claims is `state:"empty"` on that entry with
`claims:0` and a reason saying a read proved no claims. `board`/`profile` filters are
exact-match; hidden/denied profile filters use the never-match empty page shape (no
oracle), while a disallowed board slug is indistinguishable from a missing board
(`unknown`/`E_NOT_FOUND`).

### 5.6 `session_detail` — metadata-only session detail

Params: `{"profile": "<profile>", "session_id": "<session>"}` required; common page
ignored (single object). Returns `value: {"session": {…}}` with the existing session row
projection minus transcript content:

```json
{
  "session": {
    "id": "20261208_230545_a8f417c7",
    "profile": "maint-lead",
    "parent_session_id": null,
    "title": "alpha session",
    "source": "cli",
    "started_at": 1766090000,
    "last_activity_at": 1766100000,
    "effective_activity_at": 1766100000,
    "message_count": 14,
    "tool_call_count": 4,
    "model": "synthetic-model",
    "archived": false,
    "hidden": false,
    "pinned": false,
    "transcript_revision": 7,
    "parent_count": 0,
    "child_count": 1
  }
}
```

Caps: title redacted then clipped to 200; source/model ≤80; counts/timestamps integers
or `null`; `parent_count`/`child_count` may be `null` when not computed. No message
text, tool calls, or transcript preview is included; use the existing
`session_messages`/`session_search` v1.0 kinds for content. A missing or denied
profile/session returns the same `unknown`/`E_NOT_FOUND`; a found session returns `ok`
(never `empty` for a single found object; zero-row does not apply); an unreadable
profile database returns `unreachable`/`unknown` with a code. Session detail MUST NOT
claim liveness/lifecycle that the durable columns do not prove.

### 5.7 New-kind summary table

| Kind | Required params | Optional params | Item shape | Max/page | Value budget |
| --- | --- | --- | --- | --- | --- |
| `boards_list` | none | none | board row | 200 | 64 KiB |
| `tasks_list` | `board` | `status`, `assignee`, `order` | `task_summary` | 200 | 64 KiB |
| `task_summary` | `board`, `task_id` | none | one `task_summary` | 1 | 64 KiB |
| `agents_list` | none | `profile`, `since`, `until`, `state`, `provider`, `model`, `source`, `include_usage`, `order` | `agent_summary` | 200 | 64 KiB |
| `agent_summary` | `profile`, `session_id` | none | one `agent_summary` | 1 | 64 KiB |
| `workers_list` | none | `board`, `profile`, `task_id`, `run_id`, `include_stopped` | worker row + board row | 200 | 64 KiB |
| `session_detail` | `profile`, `session_id` | none | one session row | 1 | 64 KiB |

<!-- APPEND -->
