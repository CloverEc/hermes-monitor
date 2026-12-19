# M5 Federation Wire Contract v1.1 Delta (M5c)

Status: **v1.1 frozen; owner ack received 2026-12-19** (docs only; owner-approved direction, Plan A;
independent review `REVIEW-M5C-CONTRACT-20261219` completed with all eight required
changes applied — see §14).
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
| §9 Contract test list | Unchanged and still mandatory; v1.1 conformance checklist is added. | §11 |
| §10 Review resolutions | Unchanged; v1.1 review record is additive. | §14 |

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
  of returned items in `count`, and `dropped` > 0 at the top level of `value` (alongside
  the envelope's `truncated: true`, `has_more: true`, and non-null `next_cursor`). A
  truncation that returns at least one row is not an error state and has `code: null`.
- The response envelope fields are the existing MCP envelope fields (encompassing the
  v1.0 wire `response` fields plus implementation-level `signal`/`source`/
  `schema_version`): `schema_version`, signal, value, state, code, reason, source,
  read_at, next_cursor, has_more, truncated, with the v1.0 wire response also carrying
  `type`, `request_id`, `redaction`, `bytes`, the state additions in §6, and optional
  additive fields `live` and `last_good_at`. `source`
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
  `unreachable` when an existing board database is absent (`E_NOT_FOUND`) or unreadable
  (`E_UNAVAILABLE`), or `unknown` for a local schema/parse/policy failure.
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
`billing_mode` is a string enum/label (≤80 chars, redacted) or `null` when not recorded
or not applicable; it never carries raw provider credentials or paths.
`redactions` and `warnings` are arrays of redacted, path-free strings: at most 8 entries
each, each entry ≤200 chars (proposed default; empty array `[]` when none). Over-cap
entries are dropped from the tail and noted as a warning within the same cap; entries
never echo original secret values or full text.
`usage`/`delegations` are bounded numeric/string rollups from the existing usage reader
when `include_usage` is true and the data is available, otherwise `null` with an
`NA_*` marker in `why`; they never include prompts, outputs or tool content. Explicit
caps (proposed defaults): at most 16 entries each; keys ≤32 chars; string values
≤128 chars (redacted); numeric values are integers or `null` (no floats beyond integer
counts, no negative counts); over-cap entries are dropped and marked in `why`.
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
`include_stopped:true`. When `include_stopped:false`, rows whose latest durable record is
`stopped` are omitted from the `workers` array; `counts_by_status` (aggregate counts) and
each board row's `runs_by_status` still reflect the true counts including stopped
workers. A v1.0-negotiated session cannot emit `stopped` or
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
or `null`; `parent_count`/`child_count` may be `null` when not computed.
`effective_activity_at` is the integer Unix-seconds activity timestamp used for
ordering/filtering (equal to `last_activity_at` when no later durable marker exists) or
`null` when not recorded; it is advisory metadata only and never implies liveness or
lifecycle. No message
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

## 6. State vocabulary and state matrix (additive)

### 6.1 Envelope state enum

v1.0 states and their meanings are unchanged: `ok`, `stale`, `unreachable`, `empty`,
`unknown`. v1.1 adds exactly one envelope state:

**`stopped`** — positive, durable evidence that the specifically targeted worker run
has ended in a recorded terminal/stopped state (§5.5). It is an outcome state, not an
error: `code` is `null`, `value` carries the stopped worker row with `worker_state:
"stopped"` and `stop_evidence`, and it is legal only on a v1.1 session and only for a
target-specific `workers_list` request. It is never a default, never a fallback for a
failed/empty read, and never produced from cached data while the node is stale,
unreachable, disconnected, revoked, or incompatible.

Formal enum for v1.1: `ok | stale | unreachable | empty | unknown | stopped`.

The distinctions below are normative and boundary-tested:

| State | Positive meaning | May carry rows/value? | `code` | Must never be used for |
| --- | --- | --- | --- | --- |
| `ok` | Connected node completed the read and at least one item was found (or a single object was found); all returned rows are valid. | Yes | `null` (unless the v1.0 partial-page rule explicitly applies; new kinds keep `null` when at least one row is valid) | A failed/denied/disabled read, a target miss, a timeout, or a stale cache. |
| `empty` | Connected node completed a **successful zero-row** list read; no item exists in the requested, allowlisted scope; all counts that exist are genuinely zero; `has_more:false`, `next_cursor:null`, `live:true`. A successful never-match filter (including a hidden-profile filter whose answer must be indistinguishable from a never-matching name) is this ordinary empty page, not an unavailable source. | Yes, with empty kind-specific list (`boards`/`tasks`/`agents`/`workers: []`), `count:0`; single-object kinds never use `empty` | `null` | A disabled/unavailable/denied/revoked/incompatible source, empty export allowlist, or a single-object miss. |
| `stopped` | Connected v1.1 node returned positive durable terminal worker evidence for the targeted `task_id`/`run_id`. | Yes, stopped worker row + `stop_evidence`; no `next_cursor` | `null` | Silence, missing heartbeat, claim expiry, PID absence, unread board, timeout, stale/unreachable node, unfiltered list, or v1.0 session. |
| `stale` | The Hub knows the node's live state is stale (last heartbeat age ≥90 s and <180 s, or the node marks its own source stale), or a bounded freshness window has elapsed. Snapshot reads may show `last_good_at`; new on-demand summary/detail reads are not answered from cache. | No value for new v1.1 kinds (`value:null`); snapshot metadata only under v1.0 snapshot rules | `E_STALE_BUDGET` (or the node's canonical existing stale code) | Fresh data, `empty`, `stopped`, or an unqualified success. |
| `unreachable` | The node/session cannot be reached or the whole requested source cannot be read (disconnected, no active session, poll/request timeout, queue full, board database absent/unreadable, transport failure). A list may still include readable rows with per-row states and the worst row state/code; the whole-read failure carries `value:null`. | Only partial-list rows with explicit row states; never fabricated zero counts | e.g. `E_TRANSPORT_UNAVAILABLE`, `E_UNAVAILABLE`, `E_NOT_FOUND`, `E_REQUEST_EXPIRED`, `E_QUEUE_FULL`, `E_PARTIAL_NODE` | A completed zero-row read, a `stopped` target, or a successful cached answer. |
| `unknown` | The answer cannot be established: missing/denied target (no-oracle `E_NOT_FOUND`), revoked node/consumer, incompatible protocol, disabled kanban/federation, invalid consumer auth config, schema/internal/parse/scope-ambiguous failure, or invalid continuation token. | No `value` (`null`) for whole-answer failures; no fabricated rows | `E_NOT_FOUND`, `E_REVOKED`, `E_CONSUMER_REVOKED`, `E_PROTOCOL_VERSION_MISMATCH`, `E_CURSOR_INVALID`, `E_KANBAN_DISABLED`, `E_KANBAN_SCOPE_AMBIGUOUS`, `E_SCHEMA_MISMATCH`, `E_INTERNAL`, `E_FEDERATION_DISABLED`, `E_AUTH_CONFIG_INVALID`, `E_AUTH_DENIED` | `empty`, `stopped`, or a local fallback result. |

`unknown` covers both "not established" and "denied/missing" because no-oracle requires
an unauthorised resource to be indistinguishable from a missing one. It is never
rendered as an empty list.

### 6.2 Additive envelope fields

- Optional `live` boolean on v1.1 envelopes: `true` only when the answer came from a
  currently connected node/session; `false` when the Hub produced the answer from
  staleness, unreachability, revocation, incompatibility, or fail-closed suppression.
  A v1.1 node/Hub MAY omit it; a v1.1 Hub MUST include it on consumer-visible envelopes
  for new kinds. v1.0 peers ignore it as an unknown optional field.
- Optional `last_good_at` integer Unix seconds: set only when a cached last-good
  **metadata** snapshot exists and the top-level state is `stale` or `unreachable` (or
  on v1.0 snapshot success as already allowed). It never promotes a response to `ok`,
  `empty` or `stopped`; for the new on-demand kinds `value` remains `null` while
  `last_good_at` is advisory metadata only. On revoked/incompatible responses it is
  `null` (no cached value is surfaced).

### 6.3 Hub state composition (fail-closed order)

The Hub evaluates overrides in this fixed order and stops at the first applicable rule;
a lower rule never overrides a higher one:

1. **Consumer authentication/scope**: invalid/revoked consumer, missing consumer config,
   or v1.1 consumer not authorised → `unknown` with the appropriate code, `value:null`,
   `live:false`; no node request is created or queued. A denied resource/kind/detail is
   canonicalised to `unknown`/`E_NOT_FOUND`.
2. **Version compatibility**: no common version or session/header mismatch →
   `unknown`/`E_PROTOCOL_VERSION_MISMATCH`, `value:null`, `live:false`; no cached rows.
3. **Node revocation**: revoked node/session → `unknown`/`E_REVOKED`, `value:null`,
   `live:false`; no queueing, no cached rows, `last_good_at:null`.
4. **Node transport/session availability**: no active session or disconnected →
   `unreachable`/`E_TRANSPORT_UNAVAILABLE`, `value:null`, `live:false`; new requests are
   not queued; cached rows are not returned (`last_good_at` advisory metadata only).
5. **Freshness**: node stale (90–179 s) → `stale`/`E_STALE_BUDGET`, `value:null`,
   `live:false` for new on-demand kinds; node unreachable (≥180 s) or request timeout/
   queue full → `unreachable` with the canonical code, `value:null`, `live:false`.
6. **Live node response**: pass through only a response that arrived on a connected
   `1.1` session and passed signature/schema validation: `ok`, `empty`, `stopped`,
   `stale`, `unreachable` or `unknown` exactly as its validated payload/evidence
   supports. The Hub never upgrades a node `unknown`/`unreachable`/`stale` to `empty` or
   `stopped`, never synthesises `stopped` from a missing row, and never fills `value`
   for a non-ok state except the partial-list rule in §5.1/§6.4.
7. **Disconnect during an in-flight request**: if the session drops, is revoked, or a
   response is missing/invalid before the deadline, cancel/expire the request and
   return `unreachable` (or `unknown`/`E_REVOKED` if revoked) with `value:null`; never
   return `empty`/`stopped` and never return a partial page as complete (`has_more`
   must be truthful and `next_cursor` absent on the error).

For a `1.1` node response that carries `state:"stopped"` or `worker_state:"stopped"`
without the full evidence object, or on a session negotiated `1.0`, the Hub treats the
message as schema-mismatched/invalid: it does not accept the stopped state, does not map
it to `empty`, and fails closed (`unknown`/`E_SCHEMA_MISMATCH`).

### 6.4 State matrix (required conformance truth table)

For new v1.1 kinds; `live` applies to v1.1 consumer envelopes. "Value" is `null` unless
stated; partial list means readable rows may be present with per-row states while the
top-level state/code is the worst row state.

| # | Condition | Session | Top-level state | Code | Value | live | last_good_at |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | Completed read, ≥1 row, no row errors | connected 1.1 | `ok` | `null` | rows | true | absent/null |
| 2 | Completed list read, genuinely zero rows (board/tasks/agents/workers unfiltered, or an ordinary successful never-match filter) | connected 1.1 | `empty` | `null` | kind list `[]`, `count:0`, `has_more:false`, `next_cursor:null` | true | absent/null |
| 3 | Single-object target (`task_summary`, `agent_summary`, `session_detail`, targeted worker) exists | connected 1.1 | `ok` | `null` | one object | true | absent/null |
| 4 | Target missing **or** denied (board/task/agent/session/run) | connected 1.1 | `unknown` | `E_NOT_FOUND` | null | true | absent/null |
| 5 | Consumer scope/allowlist denies a kind/detail/resource, or export allowlist empty | connected or local | `unknown` | `E_NOT_FOUND` | null | false or true as applicable | absent/null |
| 6 | Targeted `workers_list` latest durable record positively terminal closed with `ended_at` and evidence, no later open claim | connected 1.1 | `stopped` | `null` | stopped worker row + `stop_evidence` | true | absent/null |
| 7 | Targeted worker has an open durable claim (not proven alive) | connected 1.1 | `ok` | `null` | row `worker_state:"active_claim"`, `liveness_proven:false` | true | absent/null |
| 8 | Targeted worker has an open/expired claim with no durable terminal record | connected 1.1 | `ok` | `null` | row `worker_state:"unknown"` | true | absent/null |
| 9 | Unfiltered `workers_list` completed read, zero open claims and no included stopped rows | connected 1.1 | `empty` | `null` | workers `[]`, count 0, board entries `empty` with counts 0 | true | absent/null |
| 10 | Board database absent for an allowlisted board (`tasks_list` whole target; per-row in lists) | connected 1.1 | `unreachable` (whole) / worst row | `E_NOT_FOUND` (absent) | null for whole; row counts `null` | true if node live, false if node unreachable | absent/null |
| 11 | Board/source unreadable, corrupt schema, read error | connected 1.1 | `unreachable`/`unknown` | `E_UNAVAILABLE`/`E_SCHEMA_MISMATCH` | null; row counts null | true | absent/null |
| 12 | Kanban disabled | connected 1.1 | `unknown` | `E_KANBAN_DISABLED` | null | true | absent/null |
| 13 | Scope ambiguous across homes | connected 1.1 | `unknown` | `E_KANBAN_SCOPE_AMBIGUOUS` | null | true | absent/null |
| 14 | Malformed params/response or internal error | connected 1.1 | `unknown` | `E_SCHEMA_MISMATCH`/`E_INTERNAL` | null | true | absent/null |
| 15 | Node stale (90–179 s since heartbeat) | any | `stale` | `E_STALE_BUDGET` | null for new kinds | false | nullable metadata only |
| 16 | Node no active session / disconnected (including during query) | none | `unreachable` | `E_TRANSPORT_UNAVAILABLE` | null | false | nullable metadata only |
| 17 | Node unreachable ≥180 s, poll timeout, request expired, queue full | any | `unreachable` | `E_TRANSPORT_UNAVAILABLE` / `E_REQUEST_EXPIRED` / `E_QUEUE_FULL` | null | false | nullable metadata only |
| 18 | Node revoked | any | `unknown` | `E_REVOKED` | null | false | null |
| 19 | No common version / header-session mismatch / old peer `E_PROTOCOL_UNSUPPORTED` | any | `unknown` | `E_PROTOCOL_VERSION_MISMATCH` (or terminal `incompatible` classification locally) | null | false | null |
| 20 | Consumer token revoked | consumer | `unknown` | `E_CONSUMER_REVOKED` | null | false | absent/null |
| 21 | Consumer token missing/invalid | consumer | `unknown` | `E_AUTH_DENIED` | null | false | absent/null |
| 22 | Continuation token malformed/tampered/expired/replayed/scope-mismatch/key retired | consumer | `unknown` | `E_CURSOR_INVALID` | null | false | absent/null |
| 23 | Federation disabled locally while `node_key` supplied | local MCP | `unknown` | `E_FEDERATION_DISABLED` | null | false | absent/null |
| 24 | Consumer auth file missing/bad mode/bad owner/symlink/invalid schema | local MCP | `unknown` | `E_AUTH_CONFIG_INVALID` | null | false | absent/null |
| 25 | Partial list: some rows readable, some row `unreachable`/`unknown` | connected 1.1 | worst row state (`unreachable` > `unknown` > `stale` > `ok` > `empty`) | worst row's canonical code | readable rows + unread rows with null counts; tail dropped only if >64 KiB | true | absent/null |
| 26 | Worker-stopped row seen on v1.0 session or evidence fields absent | v1.0 / malformed 1.1 | `unknown` | `E_SCHEMA_MISMATCH` (never accepted as `stopped`) | null | false | absent/null |
| 27 | Snapshot last-good while node stale/unreachable | v1.0 snapshot or v1.1 metadata | `stale`/`unreachable` (never `ok`/`empty`/`stopped`) | relevant stale/unreachable code | only v1.0-allowed snapshot; new kinds null | false | set |

Invariants (asserted by tests):

- `empty` implies a connected node, a completed successful read, `live:true`,
  `code:null`, zero items, and no error rows; unavailable/denied/revoked/incompatible/
  disabled/empty-allowlist cases never produce it.
- `stopped` implies a connected v1.1 node, targeted worker request, positive durable
  evidence, `code:null`, and `live:true`; silence/timeout/staleness/unreachability never
  produce it, and it never overrides a higher fail-closed rule.
- `unknown` responses carry no fabricated rows or zero counts; `value` is `null` (or
  partial-list rows only where row states are explicit and the top-level code is the
  worst state).
- Every row whose source was not read has `null` counts/timestamps; `0`/`{}`/`[]` is
  reserved for a read that succeeded and found nothing.
- A disconnect/revocation/timeout never turns a previously known page into `ok`,
  `empty`, or `stopped`; it yields `unreachable`/`unknown` with `value:null` (or partial
  rows with explicit row states only if already read and valid) and halts further
  requests fail closed.

## 7. Error codes (additive)

v1.0 codes keep their v1.0 HTTP statuses, retryability and meanings. New codes are
additive; `E_PROTOCOL_VERSION_MISMATCH`, `E_CONSUMER_REVOKED`, `E_CURSOR_INVALID`,
`E_FEDERATION_DISABLED` and `E_AUTH_CONFIG_INVALID` are the only additions to the v1.1
error surface. `E_REVOKED` is the consumer-visible classification for a revoked node as
in existing M5c mapping.

| Code | Boundary / HTTP | Retryable | Trigger | Consumer-visible envelope |
| --- | --- | --- | --- | --- |
| `E_PROTOCOL_VERSION_MISMATCH` | Hub↔node join/hello/response: HTTP 400; v1.1 error message; also mapped at consumer | No | Well-formed `protocol_versions` ranges with empty intersection, selected version outside range, selected version not highest common, or header vs signed `PROTOCOL_VERSION` vs session version mismatch. Distinct from `E_SCHEMA_MISMATCH` (malformed shape) and from v1.0 `E_PROTOCOL_UNSUPPORTED` (unknown/malformed header value on an older Hub). | `state:"unknown"`, `code:"E_PROTOCOL_VERSION_MISMATCH"`, `value:null`, `live:false`. Node marks `incompatible` terminal, no tight retry, no fallback. |
| `E_PROTOCOL_UNSUPPORTED` | Existing v1.0 Hub: HTTP 400 | No | v1.0 Hub cannot accept a header/version it does not know (including a v1.1-only advertised value). | v1.1 node maps it to the same terminal `incompatible` classification, preserving that the wire code came from an old peer; never `empty` and never local fallback. |
| `E_CONSUMER_REVOKED` | Hub consumer boundary: HTTP 401 | No | A previously issued consumer identity/token has been revoked or its consumer record is disabled. Checked before cursor or query work; no node request/queueing, no cached value. | `state:"unknown"`, `code:"E_CONSUMER_REVOKED"`, `value:null`, `live:false`. Uniform for revoked/missing consumer grant where revocation is known; invalid/unknown token uses `E_AUTH_DENIED` below. |
| `E_AUTH_DENIED` | Hub consumer boundary and node auth: HTTP 401 | No | Invalid/unknown token, signature failure, or other authentication failure. | `state:"unknown"`, `code:"E_AUTH_DENIED"` (or `E_REVOKED` when a node is revoked as existing M5c does), `value:null`, `live:false`. |
| `E_CURSOR_INVALID` | Hub consumer continuation boundary (and local MCP before enqueue): HTTP 400 when surfaced as an error; MCP envelope otherwise | No | Any continuation-token failure: wrong prefix/version, malformed encoding/JSON, MAC mismatch, tampered `kid`/`cid`/scope/`exp`/`jti`/node cursor, expired token, already-consumed JTI (replay), cross-consumer/cross-node/cross-profile/cross-board/cross-kind/params/limit mismatch, retired/revoked signing key. Response shape and timing class are identical for all causes (no oracle). A revoked/disabled consumer is rejected first with `E_CONSUMER_REVOKED` (§9.2). | `state:"unknown"`, `code:"E_CURSOR_INVALID"`, `value:null`, `live:false`, no node call is made. Caller restarts from page 1 with a fresh request; no partial data and no silent reissue. |
| `E_FEDERATION_DISABLED` | Local FleetWatch MCP (existing M5c code) | No | `node_key` supplied while federation is disabled in explicit config. Never falls back to a local read. A missing/invalid consumer-auth file while federation is enabled uses `E_AUTH_CONFIG_INVALID`. | `state:"unknown"`, `code:"E_FEDERATION_DISABLED"`, `value:null`, `live:false`. |
| `E_AUTH_CONFIG_INVALID` | Local startup/MCP (`LOAD` failure, not sent on node wire) | No | Dedicated consumer-auth file missing/unreadable, not a regular file, symlink, wrong owner, mode not exactly `0600`, parse/type/unknown-key violation, unsupported version, missing required key, or invalid field values; also an attempted Hermes config/auth discovery is not performed and its absence fails here if config is incomplete. | `state:"unknown"`, `code:"E_AUTH_CONFIG_INVALID"`, `value:null`, `live:false`; never continues with anonymous/local fallback, never logs the token. |
| `E_REVOKED` | Consumer-visible mapping (existing M5c) | No | Node/session revoked; fail closed with no cached rows. | `state:"unknown"`, `code:"E_REVOKED"`, `value:null`, `live:false`, `last_good_at:null`. |
| `E_NOT_FOUND` | Hub↔node/consumer: existing v1.0 status | No | Missing or denied resource/scope, including all no-oracle denials canonicalised from internal `E_ALLOWLIST_DENIED`/`E_FORBIDDEN`/`E_KANBAN_SCOPE_AMBIGUOUS`. | `state:"unknown"`, `code:"E_NOT_FOUND"`; reason is the canonical path-free `"not found"` (or existing reason only when it cannot distinguish denied from missing), `value:null`. |
| `E_ALLOWLIST_DENIED` | Internal only (audit/event) | No | Consumer kind/detail/node/board/profile outside scope or node export allowlist. | MUST NOT appear raw on a v1.1 consumer wire response; canonicalised to `E_NOT_FOUND` with byte-identical shape to a missing resource. Audit may record the distinction locally. |
| `E_STALE_BUDGET`, `E_PARTIAL_NODE`, `E_QUEUE_FULL`, `E_REQUEST_EXPIRED`, `E_TRANSPORT_UNAVAILABLE`, `E_RATE_LIMITED`, `E_SCHEMA_MISMATCH`, `E_INTERNAL`, `E_UNAVAILABLE`, `E_KANBAN_DISABLED`, `E_KANBAN_SCOPE_AMBIGUOUS`, `E_PARSE`, `E_BUDGET_EXCEEDED` | Existing v1.0/M5c semantics | As v1.0 | Unchanged; the state matrix §6.4 determines the envelope state/code for new kinds. | As v1.0 plus §6.4; never `empty`/`stopped` for error conditions. |

No new code is introduced for worker-stopped: it is the envelope state `stopped` with
`code:null` and mandatory positive evidence. An implementation MUST NOT emit
`E_WORKER_STOPPED` or overload an existing error code for it.

## 8. stdio consumer authentication (dedicated mode-0600 file)

### 8.1 No Hermes discovery

The stdio consumer's Hub credential comes only from a **dedicated FleetWatch
consumer-auth file** whose path is explicitly configured in FleetWatch's own config
(`consumer.auth_file`, absolute path) or by the explicit CLI flag `--consumer-config
<absolute path>`. There is no implicit default path, no environment-variable lookup
(including `HERMES_*`, `FLEETWATCH_*`; `HOME` expansion is not a discovery mechanism),
no glob/search, and no attempt to read Hermes configuration or credentials or any
consumer identity from the environment. In
particular the provider MUST NOT read, probe, stat, import, or fall back to
`~/.hermes/**`, `config.yaml`, `auth.json`, `.env`, gateway tokens, Telegram tokens,
macOS Keychain, `secret-tool`, `pass`, or any OS credential store. The existing
inbound StreamableHTTP MCP bearer gate (`http.auth_env` /
`HERMES_FLEETWATCH_TOKEN` in `mcp_server/auth.py`) is transport authentication for
inbound HTTP clients only and MUST NOT be reused, read, or treated as a Hub consumer
credential; stdio consumer auth never consults that environment variable or file search.
A test that places sentinel Hermes config/auth files at their usual locations and
records file opens must show zero reads/opens of them.

If `node_key` is supplied and federation is enabled but the dedicated file is absent,
unreadable, insecure or malformed, the request fails closed with
`E_AUTH_CONFIG_INVALID` (`unknown`, `value:null`), never with a local read and never
with an anonymous/empty answer. If federation is disabled, the existing
`E_FEDERATION_DISABLED` rule applies first. Local tools called without `node_key` do
not load the consumer-auth file and remain byte-for-byte unchanged.

### 8.2 File security validation

Validation occurs with `lstat` on the exact absolute path before any parse; all checks
are mandatory and failures never auto-repair permissions:

- the path is absolute, its final component is a regular file (not a symlink, FIFO,
  device, socket, or directory), link count is 1, and it is not replaced between
  `lstat` and open (open with `O_NOFOLLOW`/equivalent and `fstat` the opened fd);
- owner uid equals the process effective uid;
- permission bits are **exactly `0600`** (no group/other bits; `0644`, `0640`, `0660`,
  `0700`, `0400` are rejected for v1.1 clarity — an owner may `chmod 600`); ACLs or
  platform attributes that grant another principal access are rejected where the
  platform exposes them;
- parent directory is not group- or world-writable, and the file size is at most
  16 KiB;
- content is strict UTF-8 JSON; unknown top-level keys, duplicate keys, non-object
  roots, missing required keys, wrong types, non-`https` `hub_url`, invalid
  `hub_fingerprint`, invalid `consumer_id`, or unsupported `version` are rejected.
  Error reasons are generic and MUST NOT include the token or the file contents.

### 8.3 File schema (strict, version 1)

```json
{
  "version": 1,
  "hub_url": "https://hub.example-tailnet.ts.net/v1",
  "hub_fingerprint": "<lowercase-hex-pinned-hub-key-fingerprint>",
  "consumer_id": "stdio-maint-lead",
  "token": "<REDACTED-CONSUMER-TOKEN>",
  "protocol_versions": ["1.0", "1.1"]
}
```

| Key | Type / rule |
| --- | --- |
| `version` | Integer exactly `1`. Future versions require a new contract/delta. |
| `hub_url` | String, absolute `https://` URL under `/v1`, no userinfo/fragment/query, length ≤512; matches the pinned Hub endpoint. HTTP is rejected (synthetic loopback tests use loopback TLS with a synthetic pin). |
| `hub_fingerprint` | String, lowercase hex fingerprint in the same pinned-key format as the node's `hub_fingerprint`; required, no TOFU/bypass. |
| `consumer_id` | String matching `^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$`; must equal the Hub-registered consumer identity; no spaces/paths. |
| `token` | Non-empty opaque string, 32..512 bytes, no whitespace/control characters; presented only to the pinned Hub consumer boundary and treated as a secret. |
| `protocol_versions` | Exactly a two-element contiguous range such as `["1.0","1.1"]` from §4.1; omitted is not allowed in this file (explicit is required). |

The file is loaded once at provider startup and validated atomically; replacing it
requires a process restart (no implicit hot reload). The token is held in memory only,
MUST NOT appear in logs, audit events, error reasons, MCP output, crash reports, or
argument vectors, and is best-effort zeroised on shutdown. The Hub consumer API receives
the token through its existing authenticated consumer parameter; the M5c consumer
adapter must use the pinned TLS boundary from v1.0 and must not expose an
unauthenticated local bypass. Any future HTTP adapter header is outside this delta and
needs its own review. Consumer scope (nodes/boards/profiles/kinds/max_detail) remains
Hub-side allowlist state and is intersected with node-side export allowlists; a client
cannot widen either.

## 9. Continuation tokens v2 (`fwq2`)

### 9.1 Token format and payload

v1.1 consumer-visible continuation tokens use the prefix `fwq2` and the exact shape:

```
fwq2.<unpadded-base64url(canonical-payload-json)>.<lowercase-hex-HMAC-SHA256>
```

The MAC is the full 32-byte HMAC-SHA256 rendered as 64 lowercase hex characters. Tokens
are opaque to callers. Maximum token length is 4096 bytes; empty, oversized, wrong
prefix, padded base64url or non-hex MAC is `E_CURSOR_INVALID`. The payload is canonical
UTF-8 JSON (sorted keys, compact separators, no duplicate keys) with exact keys:

```json
{
  "v": 2,
  "kid": "9f2a1c7d4e6b8a30",
  "cid": "stdio-maint-lead",
  "iat": 1766199100,
  "exp": 1766200000,
  "cad": 1766202700,
  "jti": "5c1e9a7b3d2f4a6081b2c3d4e5f60718",
  "n": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "k": "tasks_list",
  "s": {
    "profile": "maint-lead",
    "board": "ops",
    "request": "<lowercase-hex-sha256>"
  },
  "c": "<node continuation cursor, non-empty, ≤2048 chars>"
}
```

| Field | Rule |
| --- | --- |
| `v` | Integer exactly `2`. `fwq1` is never accepted from a v1.1 consumer. |
| `kid` | Key identifier of the Hub cursor signing key that issued the token; 8–32 lowercase hex chars, existing in the Hub keyring. |
| `cid` | Consumer identity; MUST equal the authenticated consumer's `consumer_id`. MAC is derived per consumer (§9.2), so a token cannot be transplanted to another consumer even if payload is edited. |
| `iat`, `exp`, `cad` | Integer Unix seconds. `exp > iat`; `exp - iat ≤ CURSOR_TTL_S` (900); `cad ≥ exp`; `cad - iat ≤ CURSOR_MAX_CHAIN_S` (3600); the verifier checks `now ≤ exp`, `now ≤ cad` (Hub clock is authoritative for both issue and verify). A successor token gets `exp = min(now + CURSOR_TTL_S, cad)` and preserves `cad`; once `now > cad` continuation fails and the client restarts from page 1. |
| `jti` | 16 random bytes as 32 lowercase hex; unique per token; single-use replay identifier. |
| `n` | Node key the cursor is bound to; MUST equal the requested `node_key`. |
| `k` | Request kind; MUST equal the current kind and be one of the v1.1 listing kinds (`boards_list`, `tasks_list`, `agents_list`, `workers_list`). Single-object and worker summary kinds do not page. |
| `s.profile` | Current request's profile scope string, or JSON `null` when the kind has no profile scope. Exact match required. |
| `s.board` | Current request's board slug, or JSON `null` when not board-scoped. Exact match required. |
| `s.request` | Lowercase hex SHA-256 of canonical JSON `{"kind": k, "params": params, "page_limit": effective_limit}` where `params` is the request's params object (cursor excluded) and `effective_limit` is the integer page limit. Any change to params, filter, order, or limit changes the hash and is rejected. |
| `c` | Node-issued continuation cursor (for a `1.0` fallback node this is the node's `fwq1` token; for a `1.1` node its v1.1 node cursor). Never returned raw to consumers; forwarded to the node only after all checks pass. |

### 9.2 HMAC keying, binding and keyring

- The Hub maintains a cursor keyring of at least 32 random bytes per key, stored in a
  dedicated FleetWatch keyring file (explicit path in Hub config, mode `0600`, same
  owner/symlink/atomic-write rules as §8.2; never in Hermes config, logs, env, or source).
  Each entry has `kid` (8–32 lowercase hex), `key` (base64url 32+ random bytes), and
  state `active`, `verify-only`, or `retired`. Exactly one `active` key signs new tokens;
  `verify-only` keys verify but never sign; `retired` keys are rejected.
- For key `K_kid` and consumer `cid`, derive
  `K_consumer = HMAC-SHA256(K_kid, UTF8("fwq2-key\u0000" + cid))` and compute
  `MAC = HMAC-SHA256(K_consumer, ASCII("fwq2." + b64url_payload))`. This derives a
  distinct key per consumer and per signing key and binds the token to consumer
  identity, node (`n`), profile (`s.profile`), board (`s.board`), request/params/limit
  (`k`, `s.request`), and expiry/deadline (`iat`/`exp`/`cad`).
- **Verification order (fail closed):** (1) authenticate consumer; revoked/disabled
  consumer → `E_CONSUMER_REVOKED` (checked before cursor work); (2) check token format,
  length and base64url alphabet; (3) parse `kid` and find key; require key present and
  `active` or `verify-only` (missing/retired → `E_CURSOR_INVALID`); (4) compute and
  constant-time-compare the MAC over the raw payload before trusting decoded fields —
  mismatch → `E_CURSOR_INVALID`; (5) strict-decode JSON exact keys/types, verify `v=2`,
  `cid == consumer_id`, `now ≤ exp`, `now ≤ cad`, field ranges; (6) verify `n`, `k`,
  `s.profile`, `s.board`, `s.request` equal the current authenticated request/scope;
  (7) atomically mark `(cid, jti)` consumed in the persistent replay store, rejecting
  duplicate/race (only one concurrent request wins) → `E_CURSOR_INVALID`; (8) only then
  translate `c` to the node cursor and enqueue the node request. Every failure returns
  the same `E_CURSOR_INVALID` shape/reason class and performs no node call; no token
  content is echoed or logged.
- **Replay store:** persistent Hub state (survives restart) keyed by `(cid, jti)` with
  expiry at least `cad + CLOCK_SKEW_S` (`CLOCK_SKEW_S = 30` s proposed default, defined
  in §13.2); entries are inserted atomically
  (INSERT-if-not-exists/CAS semantics); a consumed token is never reusable, including
  after a process restart, and retries of a consumed cursor must restart from page 1.
  The store contains no token or secret beyond the JTI and expiry metadata.
- **Issuance:** the Hub issues a fresh `fwq2` token only on a successfully validated
  node page where `has_more` is true; `next_cursor` is `null` otherwise. A token is
  never issued on `empty`, `stopped`, or any error/non-`ok` response. A successful `ok`
  page truncated by the 64 KiB budget still has `code:null` and may issue a successor
  with `truncated:true` and `has_more:true`. Each
  successful continuation consumes one JTI and mints exactly one successor with a fresh
  JTI and bounded `exp` under the same `cad`. The node cursor `c` is included in the
  MAC; the Hub never reads or trusts a client-supplied node cursor outside a valid
  `fwq2` token.
- **Key rotation:** owner/Hub creates a new random `kid` as `active`; the previous active
  key becomes `verify-only` for an overlap at least `CURSOR_TTL_S` (900 s; default
  `CURSOR_ROTATION_OVERLAP_S = 1200`) and is then marked `retired`. During overlap,
  valid tokens signed with the old key verify and are replaced by successors signed
  with the new active key; after retirement old-`kid` tokens are rejected
  `E_CURSOR_INVALID`. Rotation must be persisted atomically and survive restart; no
  key is ever reused after retirement.
- **Key revocation:** an owner may mark a key `retired` or delete it immediately (for
  example on suspected compromise). All outstanding tokens with that `kid` fail closed
  with `E_CURSOR_INVALID` from the next request, even before their `exp`; the Hub
  immediately promotes/creates a new active key before issuing further cursors.
- **Consumer revocation:** revoking/disabling a consumer rejects every request from it
  with `E_CONSUMER_REVOKED` before token verification; all its outstanding continuation
  tokens are therefore unusable immediately and no cached rows are served. Re-enrolling
  a consumer under a new `consumer_id` never makes old `cid`-bound tokens valid.
- **Disconnect/stale fail-closed:** cursor validation never itself fetches cached data;
  after cursor validation passes, the state composition rules of §6.3 still apply, so a
  disconnected/stale/revoked node yields `unreachable`/`stale`/`unknown` with
  `value:null`, not cached rows, and no `stopped`/`empty`. A token consumed for a request
  that subsequently times out or is cancelled remains consumed; the client restarts from
  page 1.
- **Legacy nodes / v1.0 fallback:** on a node session negotiated `1.0`, the node's
  response `next_cursor` is its existing `fwq1` node cursor; the Hub validates the
  node response, then wraps that cursor in a new `fwq2` token for the consumer. A
  consumer-supplied `fwq1` is rejected `E_CURSOR_INVALID`; v1.0 node wire behaviour and
  node cursor rules are unchanged. Node-side cursor validation remains mandatory in
  addition to Hub validation, so a compromised/forged `c` cannot escape node checks.

## 10. Redaction, no-oracle and allowlist rules for v1.1 kinds

These restate and apply v1.0 rules to the new surface; they do not weaken v1.0.

1. **Redact before serialize and before byte accounting.** Apply the existing v1.0/node
   redaction (secrets, tokens, paths, home prefixes, hidden-profile cells, forbidden
   keys) to every new-kind object. `home`/`db_path`/`path`/`workspace`/host fields and
   the node label are dropped or replaced with `~`; no absolute path is ever sent. A
   redaction that leaves a short marker does not expose the original secret.
2. **Metadata-only summaries.** New kinds never include task description/body text,
   comments, events, session messages/transcripts, tool arguments/results, search
   results, full end-reason text, prompts, environment values, or file paths. Only the
   fields enumerated in §5 are allowed; any extra field is a schema violation. Full text
   remains reachable only via the frozen v1.0 on-demand kinds with their existing caps
   and redaction.
3. **Allowlists are intersection-only.** A v1.1 consumer can read only the intersection
   of its Hub consumer scope (`kinds`, `max_detail`, `nodes`, `boards`, `profiles`), the
   node's export allowlist, and node-local board/profile allowlists (`boards.include` /
   `sessions.allow_profiles`). No parameter, continuation token, or error path can widen
   scope. Empty export allowlist returns `unknown`/`E_NOT_FOUND`, never `empty`.
4. **No-oracle denials.** A denied node/board/profile/kind/detail/resource and a missing
   one produce the same `unknown`/`E_NOT_FOUND` with the same canonical path-free
   reason and byte-identical response shape. Internal `E_ALLOWLIST_DENIED`/`E_FORBIDDEN`
   never appears on the v1.1 consumer wire. Hidden-profile `assignee` filtering behaves
   as an ordinary never-match page (shape-identical to an unknown name); a denied board
   slug is indistinguishable from a missing slug. Error messages never echo request
   query text, paths, tokens, or resource existence details.
5. **Never equate unavailable with empty.** Missing board database, unreadable board,
   disabled kanban, transport failure, timeout, revoked consumer/node, incompatible
   version, invalid/expired/replayed cursor, stale node, and empty allowlist all produce
   non-`ok`/non-`empty` states with `value:null` (or explicit per-row states and null
   counts in a partial list). `0`/`{}`/`[]` counts are reserved for a completed read
   that found nothing; unread rows carry null counts. The §6.4 matrix is the normative
   acceptance table.
6. **Deleted/evicted data.** If a previously known task/session/board disappears
   between pages, the next page is computed from current durable state and may have
   fewer rows/`has_more:false`; a target-specific request returns `unknown`/`E_NOT_FOUND`
   (missing), never a fabricated empty/stale cache. No tombstone content is emitted.

## 11. Conformance-test checklist (v1.1 mandatory before freeze/adoption)

All tests run in the synthetic loopback environment with fake clocks and synthetic keys.
The v1.0 §9 checklist remains mandatory and unchanged in addition to this list. Tests
must be runnable with no real Hermes profile, gateway, Tailscale, Telegram, credentials,
or network beyond loopback. Each item is a required test or test group.

### 11.1 Version negotiation

- [ ] V-1 Both sides configured `["1.0","1.1"]` negotiate `1.1` at join and hello; selected
      version is echoed in `join_ack`/`hello_ack`, signed, and echoed by node in headers.
- [ ] V-2 Node `["1.0","1.1"]` with Hub pinned `["1.0","1.0"]` selects `1.0` (and reverse
      Hub `["1.0","1.1"]` with node pinned `["1.0","1.0"]` selects `1.0`); v1.1 kinds are
      rejected `E_REQUEST_UNKNOWN` on that session; `stopped`/`worker_state` are never
      emitted on it.
- [ ] V-3 Empty intersection (e.g. `["1.1","1.1"]` vs `["1.0","1.0"]`) joins fail with
      `E_PROTOCOL_VERSION_MISMATCH` (400, non-retryable); node enters terminal
      `incompatible` and does not tight-loop; no local fallback.
- [ ] V-4 Selected version outside range, not the highest common, or header/signed
      `PROTOCOL_VERSION` mismatch fails closed with `E_PROTOCOL_VERSION_MISMATCH`; node
      discards response and disconnects; Hub maps session to `unknown` with same code.
- [ ] V-5 Malformed/descending/unknown-identifier `protocol_versions` is
      `E_SCHEMA_MISMATCH`; old peer `E_PROTOCOL_UNSUPPORTED` maps locally to the same
      terminal `incompatible` classification but stays distinct on the wire.
- [ ] V-6 Live session version never changes; re-hello uses highest common and existing
      hello rate-limit/supersede/invite rules; mismatch consumes invite as any failed
      join.
- [ ] V-7 `protocol_versions` range validity across configured subranges; v1.1 Hub
      advertises full range in `hello_ack`; v1.0 peers ignore additive field per §4.

### 11.2 New kinds, JSON shapes, caps, paging

- [ ] K-1 `boards_list`: exact row fields; allowlist-only; duplicate-home first board and
      `duplicate_homes:true`; unread row has `task_count`/`counts_by_status`/
      `last_activity_at` null, row state/code; empty export allowlist is
      `unknown`/`E_NOT_FOUND` with `value:null`, never `empty`.
- [ ] K-2 `tasks_list`: exact `task_summary` fields; board required; status/assignee/order
      filters; hidden-profile assignee filter byte-identical to never-match ordinary
      empty (code null, live true); no db = `unreachable`/`E_NOT_FOUND`;
      title ≤250 with `title_chars`/`title_truncated`; labels ≤16×64; no body/comment/
      event text anywhere.
- [ ] K-3 `task_summary`: exact fields; missing or denied board/task → byte-identical
      `unknown`/`E_NOT_FOUND`; known task → `ok`, never `empty`; body never included.
- [ ] K-4 `agents_list`: filters/types enforced; `lifecycle_basis:"durable_proxy"`,
      `live_state:null`, `why.live_state:"NA_NOT_EVALUATED"`; unknown end →
      `lifecycle:"unknown"`; unrecorded usage/delegation have `null` + `NA_*` marker;
      `why` bounded ≤8 entries/80 chars; `billing_mode` string ≤80 or null;
      `redactions`/`warnings` each ≤8 entries × 200 chars (tail dropped, truncated marked);
      `usage`/`delegations` each ≤16 entries, keys ≤32 chars, string values ≤128 chars,
      numeric values integers or null (proposed defaults); over-cap behavior asserted;
      no transcript/tool content; profile missing/unreadable is non-empty error state.
- [ ] K-5 `agent_summary`: exact fields; profile+session required; missing/denied
      byte-identical `unknown`/`E_NOT_FOUND`; `agent_id` wire is `<profile>|<session>`
      with no host/node prefix; no transcript.
- [ ] K-6 `workers_list`: claim row proves dispatch not liveness; `active_claim` has
      `liveness:"claim_open"`, `liveness_proven:false`; targeted positive durable
      terminal record (each allowed status) yields top-level `stopped`, code null,
      `stop_evidence`, `stopped_at`=ended_at; expired/open-no-terminal is
      `worker_state:"unknown"`; missing heartbeat/PID/claim expiry/silence never
      produce stopped; unfiltered list never top-level `stopped`; board entries null
      counts when unread; `include_stopped` behavior (false omits stopped rows from
      `workers` while aggregate `counts_by_status`/`runs_by_status` retain true counts;
      true includes them).
- [ ] K-7 `session_detail`: exact fields; no message/tool/transcript content; title ≤200;
      parent/child counts nullable; `effective_activity_at` integer Unix seconds or null
      (advisory only, equals `last_activity_at` when no later marker); missing/denied
      byte-identical `unknown`/`E_NOT_FOUND`; never `empty` for single found/missing.
- [ ] K-8 Every new kind field allowlist is asserted: extra prohibited fields
      (`body`, `comments`, `events`, `messages`, `transcript`, `transcripts`,
      `search_results`, `tool_calls`, `tool_results`, `home`, `path`, `db_path`,
      `workspace`, host fields) are rejected by validators and absent from output.
- [ ] K-9 Page limits: default 50; limit 1..200; 0/negative/201/non-int →
      `E_SCHEMA_MISMATCH`; MCP clamping reports effective limit/truncated; 200 items
      cap; 64 KiB value budget drops tail with `truncated:true`, `has_more:true`,
      non-null cursor, `dropped>0`; truncation with ≥1 row has `code:null`; single-page
      completion has `has_more:false`/`next_cursor:null`; stable ordering + tiebreak.
- [ ] K-10 Unknown optional params ignored; wrong param types/missing required fields →
      `E_SCHEMA_MISMATCH`; arbitrary paths/SQL/URLs rejected by schema; all new kinds
      read-only and never open a board/profile DB read-write.

### 11.3 State vocabulary and matrix

- [ ] S-1 Every row 1–27 of §6.4 has a test asserting exact top-level state, code, value,
      `live`, `last_good_at` (including `value:null` where required).
- [ ] S-2 `empty` only on connected successful zero-row list read with `code:null`,
      `live:true`, no error rows; unavailable/disabled/denied/revoked/incompatible/
      empty-allowlist scenarios never produce `empty`.
- [ ] S-3 `stopped` only connected v1.1 targeted worker with full durable positive
      evidence, `code:null`, `live:true`; never from stale/unreachable/timeout/revoked/
      incompatible/cached data; v1.0 session or missing evidence → schema-rejected
      `unknown`, never accepted as `stopped`.
- [ ] S-4 `stale` at 90 s boundary and `unreachable` at 180 s boundary via fake clock; new
      on-demand kinds return `value:null`; `last_good_at` is metadata only and never
      promotes a response; no cached rows for new kinds.
- [ ] S-5 Disconnect/revocation/timeout in flight → cancel/expire + `unreachable`/
      `unknown`, `value:null`, no partial page labelled complete, truthful `has_more`;
      revoked node `unknown`/`E_REVOKED`, `last_good_at:null`.
- [ ] S-6 Partial list with readable + unread rows → top-level worst row state/code,
      readable rows retained, unread rows null counts, tail dropped only for budget;
      worst-state precedence `unreachable > unknown > stale > ok > empty`.
- [ ] S-7 `live` true only from connected 1.1 node; false for stale/unreachable/revoked/
      incompatible/fail-closed; v1.0 peers ignore it; `last_good_at` null on revoked/
      incompatible.

### 11.4 No-oracle, redaction and allowlist

- [ ] N-1 Denied vs missing node, board, profile, task, agent, session, run produce
      byte-identical `unknown`/`E_NOT_FOUND` response shape and canonical reason; timing
      class indistinguishable in synthetic test tolerance.
- [ ] N-2 Internal `E_ALLOWLIST_DENIED`/`E_FORBIDDEN` never appears raw on v1.1 consumer
      wire; audit may retain the distinction locally; denied kind/detail canonicalised
      like missing.
- [ ] N-3 Consumer scope ∩ node export allowlist ∩ local board/profile allowlist enforced;
      no parameter/cursor/error path widens scope; empty node export allowlist →
      `unknown`/`E_NOT_FOUND`.
- [ ] N-4 Redaction before serialization and byte accounting: secrets, tokens, paths,
      home prefix, hidden-profile cells; no absolute path/host/node-label leak; new-kind
      output contains no prohibited full text; error reasons never echo query text,
      paths, tokens, or existence details.
- [ ] N-5 Disappearing board/task/session between pages: next page reflects current
      durable state; missing target is `unknown`/`E_NOT_FOUND`, never fabricated empty/
      cached content or tombstone text.

### 11.5 Consumer auth file (mode 0600)

- [ ] A-1 Valid dedicated file with mode `0600`, own uid, regular non-symlink, safe
      parent loads and authenticates against synthetic Hub; no environment variable,
      default path, or search is needed.
- [ ] A-2 Rejected modes (`0644`, `0640`, `0660`, `0700`, `0400`), wrong owner, symlink,
      hardlink count >1, directory/FIFO, group/world-writable parent, size >16 KiB,
      invalid UTF-8/JSON, duplicate keys, unknown top-level key, wrong types, non-https
      URL, missing/invalid pin, malformed `consumer_id`, bad `protocol_versions` all
      fail closed with `E_AUTH_CONFIG_INVALID`, `unknown`, `value:null`; no auto-chmod.
- [ ] A-3 Sentinel Hermes config/auth files (`~/.hermes/**`, `auth.json`, `.env`,
      gateway/Telegram token files) are never opened/statted/read (instrument file opens);
      `HERMES_*`/`FLEETWATCH_*`/`HERMES_FLEETWATCH_TOKEN` env values are ignored; MCP
      inbound `http.auth_env` bearer is never used as Hub consumer credential.
- [ ] A-4 Token never appears in logs, audit, error reasons, MCP output, crash text or
      argv; file loaded once, restart picks up replacement; no hot reload.
- [ ] A-5 With federation disabled, `node_key` yields `E_FEDERATION_DISABLED` first; with
      federation enabled and file invalid/missing, `E_AUTH_CONFIG_INVALID` with no local
      fallback; local calls without `node_key` do not load the file and stay unchanged.
- [ ] A-6 Consumer revoked/disabled → `E_CONSUMER_REVOKED` before cursor validation or
      node queueing; invalid token → `E_AUTH_DENIED`; neither returns rows/empty.

### 11.6 Continuation tokens (`fwq2`)

- [ ] C-1 Valid token round-trips page 1→2→3; payload fields exact/canonical; MAC full
      64 hex; token length ≤4096; successor gets fresh `jti`, bounded `exp`, preserved
      `cad`; chain fails after `cad` (fake clock); `next_cursor:null` when no more rows.
- [ ] C-2 Tampering any of prefix/version/base64/padding/JSON/MAC/`kid`/`cid`/`iat`/
      `exp`/`cad`/`jti`/`n`/`k`/`s.profile`/`s.board`/`s.request`/`c` rejects
      `E_CURSOR_INVALID` before any node call; same uniform shape/reason/timing class.
- [ ] C-3 Cross-consumer transplant fails (per-consumer derived key + `cid` check);
      changing node, profile, board, kind, filters, order, or page limit fails
      `E_CURSOR_INVALID`; token cannot widen consumer or node scope.
- [ ] C-4 Expired token (`now > exp`), absolute-chain expiry, malformed/oversize token,
      empty `c`, missing/retired `kid` fail `E_CURSOR_INVALID`; raw `fwq1` from consumer
      rejected; v1.0 node `fwq1` cursor is wrapped into `fwq2`.
- [ ] C-5 Replay: reused `(cid,jti)` fails `E_CURSOR_INVALID` sequentially and
      concurrently (exactly one atomic winner); replay store survives Hub restart;
      consumed token stays consumed after request timeout/cancel/error; restart from
      page 1 works; replay-store entry expiry equals `cad + CLOCK_SKEW_S`
      (`CLOCK_SKEW_S=30` proposed default).
- [ ] C-6 Rotation: new active key signs; old key `verify-only` accepts until overlap ≥900 s
      then `retired` rejects; successors signed by new key; no key reuse; rotation persisted
      across restart.
- [ ] C-7 Revocation: retiring/deleting a key immediately rejects all its outstanding
      tokens (`E_CURSOR_INVALID`) and a new active key can be created; revoking consumer
      rejects all requests `E_CONSUMER_REVOKED` before cursor/node work; re-enrolling a
      new consumer id does not validate old tokens.
- [ ] C-8 Issuance rules: cursor only on successful `ok` with `has_more:true`; never on
      `empty`, `stopped`, error, partial/error rows; `next_cursor` never raw node cursor;
      token/MAC/JTI never logged or echoed; cursor validation itself never reads cache.

### 11.7 MCP, compatibility and regression gates

- [ ] M-1 `TOOL_NAMES` still exactly 18 and unchanged names; no `hub_*` family; local
      tool schemas unchanged except optional `node_key` on approved existing tools; local
      outputs without `node_key` byte-identical (including `fleet_info`/snapshot).
- [ ] M-2 Remote calls via one existing MCP server/router preserve default-off behavior:
      omitted/empty `node_key` is local; supplied `node_key` with federation disabled
      is `E_FEDERATION_DISABLED`; never falls back local; first-slice kinds route
      through existing tools with no required new argument.
- [ ] M-3 Core/plugin imports remain stdlib-only; federation import optional; missing
      `cryptography` disables federation with doctor `E_FEDERATION_DISABLED`; no real
      network/credentials/Hermes discovery in tests.
- [ ] M-4 Full v1.0 §9 contract suite passes unchanged; v1.0 peers unaffected by
      additive fields/codes/states; v1.0 frozen text semantics untouched (only pointer).
- [ ] M-5 Deterministic JSON/schema validation for both directions on new kinds (node and
      Hub), including coded rejects and unknown optional fields ignored; response
      signatures/Hub signatures cover selected protocol version and new envelopes.

## 12. Minimal first slice (two synthetic nodes, one MCP entry point)

Purpose: prove the v1.1 delta end-to-end without expanding the MCP surface beyond
optional `node_key`, using **synthetic loopback only** (no real Hermes/gateway/
Tailscale/Telegram/credentials). The single entry point remains the existing FleetWatch
MCP server (`hermes-fleetwatch-mcp`, stdio); the in-process Hub query router
(`_hub_query_document`) dispatches all remote reads. Existing 18 tool names stay
unchanged; `node_key` is the only additive parameter on the tools used by this slice
(`fleet_boards`, `fleet_tasks`, and the already-routed `fleet_task_detail`,
`fleet_sessions`/`fleet_agents`). No new tool, no `hub_*` family, no required parameter.

### 12.1 Nodes and fixtures

- **`mac-like`** (synthetic node key `aaaaaaaa…`, synthetic Ed25519/credential; loopback
  TLS with test CA/pin):
  - board `mac-ops` (readable): 2 tasks (`T-101` in progress assigned to visible
    profile, `T-102` done), counts/last activity set; plus allowlisted board
    `mac-missing` with no `kanban.db` to prove an unread row is `unreachable`/coded with
    null counts, never zero/empty.
  - task summary target `mac-ops/T-101`; missing target `T-999`.
  - agent/session `mac-prof`/`sess-mac-1`: durable session row with one message count
    and unknown end (`lifecycle:"unknown"`, `live_state:null`, `why` marker); missing
    session `sess-mac-404`; no transcript in summary/detail.
- **`thinkpad-like`** (synthetic node key `bbbbbbbb…`, different synthetic credentials):
  - board `tp-ops` (readable): 1 task `T-201`, distinct profile `tp-prof`; board
    `tp-empty` readable with zero tasks to prove `empty`/`code:null`/`live:true`;
  - session `sess-tp-1` under `tp-prof`; board allowlist and profile scope distinct from
    `mac-like` so cross-node routing/isolation and continuation binding are observable.
- Consumer `stdio-maint-lead`: Hub consumer scopes allow both nodes, boards/profiles
  needed for the tests, a third allowlisted-but-scope-denied board/profile for no-oracle
  comparison, and a kind not in scope; auth from dedicated mode-`0600` temp file with
  synthetic token; synthetic `fwq2` keyring; fake clock. Fixtures have one page limit
  small enough (for example `limit=1` on `boards_list`/`tasks_list`) to exercise a
  two-page `fwq2` continuation inside the slice.

### 12.2 Kinds in the first slice

In scope: `boards_list`, `tasks_list`, `task_summary`, `agent_summary`, `session_detail`
(Kanban list, task/agent summary, session detail) plus the version-negotiation,
consumer-auth, continuation-token and state rules needed to serve them. `agents_list`,
`workers_list`, and worker-stopped UI rendering are slice 2; the `stopped` state and
`worker_state` remain defined and matrix-covered by §11 (and MUST land before v1.1 is
declared conformant/adopted).

### 12.3 First-slice acceptance (all through the one MCP entry point)

1. `fleet_boards(node_key="mac-like")` returns `boards_list` with `mac-ops` ok and
   `mac-missing` unreachable/null counts; `fleet_boards(node_key="thinkpad-like")` returns
   only its boards (isolation); local `fleet_boards()` is byte-identical to pre-v1.1.
2. `fleet_tasks(board="mac-ops", node_key="mac-like")` returns `task_summary` rows via
   `tasks_list`, paginates with a `fwq2` cursor (page 2 succeeds; changed filter/limit or
   cross-node cursor = `E_CURSOR_INVALID`); `tp-empty` returns ordinary `empty` with
   `code:null`.
3. `fleet_task_detail(board="mac-ops", task_id="T-101", node_key="mac-like")` returns
   metadata-only `task_summary` (`ok`, no body); missing task and denied board both
   return byte-identical `unknown`/`E_NOT_FOUND`.
4. Agent/session summary reads through the existing session/agent remote path return
   `agent_summary`/`session_detail` metadata (`ok` with `live_state:null`/no transcript);
   missing and denied profile/session both `unknown`/`E_NOT_FOUND`; never `empty`.
5. A simulated disconnect/revocation/timeout returns `unreachable`/`E_REVOKED` with
   `value:null`, no cached rows, and no local fallback; consumer-auth file mode/owner/
   Hermes-sentinel tests and `E_FEDERATION_DISABLED`/`E_AUTH_CONFIG_INVALID` pass.
6. Version negotiation tests: both nodes negotiate `1.1` by default; pinned `1.0` peer
   falls back to `1.0` and rejects new kinds (`E_REQUEST_UNKNOWN`); empty intersection is
   `E_PROTOCOL_VERSION_MISMATCH` terminal `incompatible`.
7. MCP server lists exactly the same 18 tools; no new args besides optional `node_key`;
   local outputs unchanged.

## 13. File-level plan

### 13.1 Docs (this branch, docs only)

- `docs/design/m5-contract-v1.1-delta.md` — this additive delta (normative proposal).
- `docs/design/m5-contract.md` — **no semantic edits**; add only a pointer note after the
  status header stating v1.0 remains frozen and is extended additively by this delta
  (section relation table in delta §3). Every v1.0 section stays verbatim.
- `docs/design/m5-hub-federation.md` — not modified (frozen companion design); no
  conflict resolution performed here because v1.0 is authoritative.
- No code, tests, config, credentials or implementation files are created on this branch.

### 13.2 Implementation plan for the approved follow-up branch (not this branch)

Paths are relative to the existing layout on `feature/m5c-hub-query`; new files are
additive, and federation remains an optional extra (core/plugin stdlib-only; missing
`cryptography` disables federation).

| File | Planned change |
| --- | --- |
| `src/hermes_fleetwatch/federation/limits.py` | Add `PROTOCOL_VERSION` 1.1 / `SUPPORTED_PROTOCOL_VERSIONS=("1.0","1.1")`, new-kind caps/budgets (`PAGE_MAX_ITEMS=200` already; new-value 64 KiB guard, title 250/session title 200, 4096 token, `CURSOR_TTL_S=900`, `CURSOR_MAX_CHAIN_S=3600`, `CLOCK_SKEW_S=30` (proposed default; replay-store expiry is `cad + CLOCK_SKEW_S`), rotation overlap 1200), capabilities additions. Keep all v1.0 constants. |
| `src/hermes_fleetwatch/federation/schemas.py` | Extend `REQUEST_KINDS` with the seven kinds; `RESPONSE_STATES` with `stopped`; per-kind required/optional param/field validation; forbid new-kind full-text/path fields; validate `worker_state` evidence and optional `live`/`last_good_at`; version-gate acceptance by negotiated session. |
| `src/hermes_fleetwatch/federation/errors.py` | Add `E_PROTOCOL_VERSION_MISMATCH`, `E_CONSUMER_REVOKED`, `E_CURSOR_INVALID`, `E_AUTH_CONFIG_INVALID`; keep existing codes/status table unchanged; internal `E_ALLOWLIST_DENIED` canonicalisation. |
| `src/hermes_fleetwatch/federation/consumer_auth.py` (new) | Dedicated mode-`0600` auth-file loader/validator: absolute explicit path, `lstat`/`O_NOFOLLOW`/`fstat`, owner/mode/parent/size/strict-JSON schema, zero Hermes/env discovery, token non-logging/redaction, fail-closed error code; unit-test seam for injected open/stat. |
| `src/hermes_fleetwatch/federation/cursor.py` (new) | `fwq2` canonical payload encode/decode, per-consumer HMAC key derivation, keyring file loader/validation/state machine (`active`/`verify-only`/`retired`), constant-time verify, strict field checks, uniform `E_CURSOR_INVALID`, replay-store interface. |
| `src/hermes_fleetwatch/federation/config.py` | Add explicit config keys for `consumer.auth_file`, cursor keyring path, protocol version range; strict validation/no implicit discovery/env fallback; keep default-off. |
| `src/hermes_fleetwatch/federation/store.py` | Persistent replay JTI table `(cid,jti,expires_at)` with atomic insert and retention ≥`cad+skew`; keyring persistence helpers if stored via store; schema/version migration additive; no token storage. |
| `src/hermes_fleetwatch/federation/query.py` | Node API builders/dispatch for new kinds (reuse core readers/documents), v1.1 node cursor and validation, version gating, `stopped` evidence checks, `live`/`last_good_at`, state composition/mapping, no-oracle error canonicalisation, `fwq2` issue/wrap/verify hooks, fail-closed disconnect/timeout handling. |
| `src/hermes_fleetwatch/federation/hub.py` | Highest-common version negotiation in join/hello/hello_ack (advertise range, sign selected); v1.1 request routing/validation; consumer revocation/scope (`E_CONSUMER_REVOKED`, denied→`E_NOT_FOUND`); `fwq2` issuance/verification and replay consume before enqueue; key rotation/revocation hooks; no cached rows for new kinds. |
| `src/hermes_fleetwatch/federation/node.py` | v1.1 join/hello range advertisement/verification, selected-version checks; dispatch new kinds; emit only negotiated-version fields; positive-evidence validation for stopped; terminal `incompatible` persistence and backoff; no behavior change for `1.0`. |
| `src/hermes_fleetwatch/mcp_server/tools.py` | Single hub-query router mapping existing tools to new kinds; remote projections summarizing metadata only; optional `node_key` on `fleet_boards`/`fleet_tasks`/`fleet_agents` needed by slice 1 (existing `fleet_task_detail`/`fleet_sessions` already wired); `E_FEDERATION_DISABLED`/`E_AUTH_CONFIG_INVALID` envelopes; local paths untouched; no new tools. |
| `src/hermes_fleetwatch/mcp_server/server.py` | Pass optional `node_key` through the existing tool signatures where added; inject dedicated consumer-auth provider; keep `TOOL_NAMES` at 18; stdio unchanged without `node_key`. Do not use `mcp_server/auth.py` env bearer for consumer auth. |
| `tests/test_federation_version_negotiation.py` (new) | V-1..V-7. |
| `tests/test_federation_v11_contract.py` (new) | K-1..K-10, N-1..N-5, schema/state matrix (S-1..S-7; worker cases when workers_list lands in slice 2). |
| `tests/test_consumer_auth_file.py` (new) | A-1..A-6 including mode/owner/symlink/sentinel-Hermes-open checks. |
| `tests/test_federation_cursor_v2.py` (new) | C-1..C-8 including tamper matrix, concurrent replay, rotation/revocation, restart persistence. |
| `tests/test_federation_first_slice.py` (new) | Two synthetic nodes (`mac-like`, `thinkpad-like`), fixture traversal through the single MCP router, isolation/no-oracle/empty-vs-unavailable/continuation page-2, fail-closed. |
| `tests/test_mcp_server.py` | Keep/extend `len(TOOL_NAMES) == 18`; assert tool names/schemas change only by optional `node_key`; local byte-stability. |
| `tests/test_import_guard.py` / `test_federation_disabled.py` | Extend import/stdlib-only and missing-`cryptography`/default-off checks to new modules. |
| `docs/m5c-design.md` (implementation branch only, after approval) | Record slice status/decisions and link this v1.1 delta; no change to this proposal branch. |

Slice ordering after this doc: (1) version negotiation + auth file + `fwq2` + schema/state
foundation; (2) first-slice kinds through the single MCP router with the two synthetic
nodes; (3) remaining `agents_list`/`workers_list` + worker-stopped rendering conformance
to complete §11 before declaring v1.1 adopted.

## 14. Review status and freeze rule

Status: **v1.1 frozen; owner ack received 2026-12-19** (Plan A, docs stacked on PR #35). Independent review
`REVIEW-M5C-CONTRACT-20261219` returned APPROVE_WITH_CHANGES with eight required textual
changes; all eight (RC-1..RC-8) are applied in this revision, with new numeric caps
recorded as proposed defaults and mirrored in the §11 conformance checklist. The text is
frozen as v1.1 pending owner acknowledgement (`owner ack`); it becomes fully adopted
only on that ack, per the v1.0 freeze rule, and any further textual change requires a
new review pass. Owner ack is recorded: implementations may treat these sections as the approved contract.
No real-host, credential, network or MCP access is
authorised. The v1.0 contract remains frozen and in force unchanged. The only edit to
the frozen v1.0 file remains the additive pointer note. Reviewers should verify:
additive-only relation to v1.0 (§3), exact JSON fields/caps/paging (§5), state matrix
and never-empty invariants (§6), new error codes/distinctness (§7), consumer auth file
no-discovery/0600 rules (§8), `fwq2` binding/rotation/replay semantics (§9),
conformance checklist coverage (§11), and the first-slice/file plan (§12–§13).

### 14.1 Review resolutions (REVIEW-M5C-CONTRACT-20261219)

| RC | Resolution in this revision |
| --- | --- |
| RC-1 | `CLOCK_SKEW_S=30` (proposed default) added to §13.2 `limits.py`; §9 replay-store expiry cites `cad + CLOCK_SKEW_S`; C-5 asserts replay-store expiry. |
| RC-2 | §5.1 now distinguishes the existing MCP envelope fields (including `signal`/`source`/`schema_version`) from the v1.0 wire `response` schema (`type`, `request_id`, `redaction`, `bytes`). |
| RC-3 | §5.4 documents `billing_mode`, `redactions`, `warnings`; §5.6 documents `effective_activity_at`. |
| RC-4 | §5.4 sets explicit `usage`/`delegations` caps: ≤16 entries, keys ≤32 chars, string values ≤128 chars; numeric values integers or null (proposed defaults). |
| RC-5 | §5.4 caps `redactions`/`warnings` at ≤8 entries × 200 chars each (proposed defaults; over-cap drops marked). |
| RC-6 | §5.5 states `include_stopped:false` omits stopped rows from `workers` while aggregate `counts_by_status`/`runs_by_status` keep true counts. |
| RC-7 | §5.2 distinguishes absent board db (`E_NOT_FOUND`) from unreadable (`E_UNAVAILABLE`). |
| RC-8 | §5.1 clarifies `dropped` is at the top level of `value` alongside envelope `truncated`/`has_more`/`next_cursor`. |

