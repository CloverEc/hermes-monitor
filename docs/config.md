# Configuration reference

`hermes-fleetwatch` reads one JSON object (YAML is accepted by the MCP server, which
converts it to the same mapping). Validation is **strict**: an unknown key, a wrong
type, or an out-of-range value raises `ConfigError` naming the offending field path
(`$.sessions.max_limit`), and the run exits `4`. A typo can never silently fall back
to a default.

`homes` is required and non-empty — the tool refuses to assume an implicit
`~/.hermes`, because guessing a home is guessing someone's data. Every other section
is optional; the defaults below are what you get when the section is absent.

Normative sources: DESIGN §6.4 for the section layout, §5.9 for the session read
model, §6.2 for the HTTP transport. Machine-readable form:
`src/hermes_fleetwatch/schema/fleetwatch-config.schema.json`.

## Full default document

Copy-paste this and edit what you need; every value shown is the built-in default.

```json
{
  "homes": ["~/.hermes"],
  "nodes": [],
  "boards": { "include": [], "exclude": [] },
  "poll": {
    "interval_s": 60,
    "stale_factor": 2.0,
    "ssh_timeout_s": 8.0,
    "copy_small_max_bytes": 33554432
  },
  "thresholds": {
    "heartbeat_stall_s": 300,
    "heartbeat_stale_s": 3600,
    "claim_stale_s": 14400,
    "goal_stall_s": 900,
    "loop_ticker_s": 200,
    "cron_heartbeat_s": 200,
    "cron_script_timeout_s": 3600,
    "barrier_wait_s": 1800,
    "barrier_grace_s": 120,
    "resume_grace_polls": 2,
    "failure_limit": 2,
    "blocked_stale_s": 86400,
    "aggressive": false,
    "orphan_retention_override_days": null,
    "reclaim_storm_per_10min": 5,
    "worker_pid_trust": true
  },
  "resources": {
    "disk_free_min_bytes": 5368709120,
    "min_free_percent": 5.0,
    "du_cache_ttl_s": 300,
    "du_max_entries": 200000
  },
  "journal": { "path": "", "daily_retention_days": 14, "node_timeout_s": 10 },
  "http": {
    "enabled": false,
    "host": "127.0.0.1",
    "port": 8765,
    "auth_env": "HERMES_FLEETWATCH_TOKEN"
  },
  "redaction": { "extra_patterns": [], "extra_patterns_file": null },
  "sessions": {
    "allow_profiles": [],
    "default_limit": 30,
    "max_limit": 100,
    "max_message_chars": 4000,
    "response_budget_bytes": 65536
  },
  "kanban": {
    "enabled": true,
    "include_comment_body": false,
    "comment_page_limit": 20,
    "comment_body_budget_bytes": 32768,
    "max_comment_chars": 4000
  }
}
```

## `homes` (required)

| key | type | required | meaning |
| --- | --- | --- | --- |
| `homes` | array of paths | yes | One entry per `HERMES_HOME` to read. `~` is expanded. Must contain at least one path. |

Paths are read, never written. A missing or unreadable home yields an
`insufficient_evidence` envelope, not a crash.

## `nodes`

| key | type | default | meaning |
| --- | --- | --- | --- |
| `nodes[].name` | string | — (required) | Node label used in every envelope. |
| `nodes[].ssh_user` | string \| null | `null` | SSH user for a remote node. |
| `nodes[].ssh_key` | string \| null | `null` | SSH private key path for a remote node. |
| `nodes[].enabled` | boolean | `true` | Set `false` to keep a node defined but unpolled. |

## `boards`

Board visibility is an allowlist: a board that is not named is never read, counted or
echoed.

| key | type | default | meaning |
| --- | --- | --- | --- |
| `boards.include` | array of fnmatch patterns | `[]` | Board slugs to surface. Empty means **no boards**. |
| `boards.exclude` | array of fnmatch patterns | `[]` | Patterns to subtract; wins over an include match. |

`--board SLUG` adds a pattern for a single run.

## `poll`

| key | type | default | meaning |
| --- | --- | --- | --- |
| `poll.interval_s` | integer | `60` | Loop cadence for a long-running monitor. |
| `poll.stale_factor` | number | `2.0` | A metric older than `interval_s × stale_factor` is stale. |
| `poll.ssh_timeout_s` | number | `8.0` | SSH connect/read timeout for remote nodes. |
| `poll.copy_small_max_bytes` | integer | `33554432` | SQLite files up to this size are copied to scratch before reading (32 MiB); bigger files are read off a `mode=ro` handle. |

## `thresholds`

Every key is consumed by a detector; keys without a consumer were removed rather than
left as decorative config.

| key | type | default | meaning |
| --- | --- | --- | --- |
| `thresholds.heartbeat_stall_s` | integer | `300` | Gateway heartbeat freshness budget. |
| `thresholds.heartbeat_stale_s` | integer | `3600` | Claim heartbeat older than this is a stale worker. |
| `thresholds.claim_stale_s` | integer | `14400` | A dispatcher claim may be reclaimed after this long. |
| `thresholds.goal_stall_s` | integer | `900` | Active goal/loop with no turn for longer than this is stalled. |
| `thresholds.loop_ticker_s` | integer | `200` | `/loop` ticker bound. A loop **at least three ticks** overdue is stalled (`>= 3 × loop_ticker_s`). |
| `thresholds.cron_heartbeat_s` | integer | `200` | Cron ticker silence bound (`ticker_silent`). |
| `thresholds.cron_script_timeout_s` | integer | `3600` | Longest legitimate cron script run; bounds the missed-run reclaim window. |
| `thresholds.barrier_wait_s` | integer | `1800` | Longest legitimate wait barrier. |
| `thresholds.barrier_grace_s` | integer | `120` | Grace past `waiting_until` before `wait_barrier_expired`. |
| `thresholds.resume_grace_polls` | integer | `2` | Polls of grace before `goal_resume_failed`. |
| `thresholds.failure_limit` | integer | `2` | Consecutive failed/crashed runs before `spawn_failed`. |
| `thresholds.blocked_stale_s` | integer | `86400` | A task blocked this long (without an explicit human/peer await) is stuck. |
| `thresholds.aggressive` | boolean | `false` | Opt into aggressive cleanup judgments. |
| `thresholds.orphan_retention_override_days` | integer \| null | `null` | Overrides the board's `done_sub_retention_days` for `worktree_orphan`. |
| `thresholds.reclaim_storm_per_10min` | integer | `5` | Reclaims per 10 minutes before `reclaim_storm`. |
| `thresholds.worker_pid_trust` | boolean | `true` | Trust a live worker pid over heartbeat age. |
| `thresholds.agent_activity_window_s` | integer | `86400` | M3.1b: how far back a session may have been active and still appear in `fleet_status.agents`. |
| `thresholds.agent_stop_s` | integer | `3600` | M3.1b: zero activity evidence for longer than this (plus absence from `active_sessions`) is the only path to the `stopped` verdict. |
| `thresholds.agent_goal_stall_s` | integer | `3600` | M3.1b: agent-row goal idle bound (`stalled` when a turn is older than this and no wait is mechanically backed). |
| `thresholds.agent_barrier_grace_s` | integer | `200` | M3.1b: grace for an expired `waiting_until` and for a free-text `waiting_reason` before a wait counts as unbacked. |
| `thresholds.agents_limit` | integer | `200` | M3.1b: hard cap on `fleet_status` agent rows per node (must be >= 1, validated at config load); `agents_truncated`/`agents_total`/`agents_shown` report when it bites, the kept page is ranked by actionable state then recency, and the node verdict is computed before the clip (FM-31f). `fleet_agents` remains the paginated full-set API. |

## `resources`

| key | type | default | meaning |
| --- | --- | --- | --- |
| `resources.disk_free_min_bytes` | integer | `5368709120` | Warn below this many bytes free (5 GiB). |
| `resources.min_free_percent` | number | `5.0` | Warn below this fraction of the volume. |
| `resources.du_cache_ttl_s` | integer | `300` | Reuse an in-memory subtree size for this long. |
| `resources.du_max_entries` | integer | `200000` | Hard cap on filesystem entries visited per `du` walk. |

## `journal`

| key | type | default | meaning |
| --- | --- | --- | --- |
| `journal.path` | string | `""` | Journal location. Empty means "journal disabled". Only fleetwatch's own state is ever written here — never a `HERMES_HOME`. |
| `journal.daily_retention_days` | integer | `14` | Daily-file retention. |
| `journal.node_timeout_s` | integer | `10` | Per-node journal read timeout. |

## `http` (MCP StreamableHTTP listener, DESIGN §6.2/§6.4)

| key | type | default | meaning |
| --- | --- | --- | --- |
| `http.enabled` | boolean | `false` | A listening socket is opt-in; stdio is always available. |
| `http.host` | string | `"127.0.0.1"` | Bind address. Non-loopback requires a token **and** `--i-know-this-is-public`. |
| `http.port` | integer | `8765` | 1–65535. |
| `http.auth_env` | string | `"HERMES_FLEETWATCH_TOKEN"` | Environment variable holding the bearer token. |

The token is never written to config, logs or a file, and `auth.json` is never read.

## `redaction`

Output redaction is always on; these keys only add patterns.

| key | type | default | meaning |
| --- | --- | --- | --- |
| `redaction.extra_patterns` | array of strings | `[]` | Extra regular expressions to mask, applied in addition to the built-in set (`sk-proj-…`, `ghp_…`, `password=…`, `Authorization: Bearer …`, …). |
| `redaction.extra_patterns_file` | string \| null | `null` | File with one pattern per line. |

Built-in rules also mask whole PEM private-key blocks: everything from
`-----BEGIN … PRIVATE KEY-----` through the matching `-----END … PRIVATE KEY-----` (any
label — RSA/EC/DSA/ENCRYPTED/OPENSSH/plain) becomes `[REDACTED:PEM]`. An unterminated
block is masked to the end of the string (fail-closed), so truncated evidence cannot leak
key material.

## `logs` (shared log sampling, Q1b)

| key | type | default | meaning |
| --- | --- | --- | --- |
| `logs.scrub_shared_ids` | boolean | `true` | Rewrite bare session/goal id tokens in **shared** log samples to `<id:scrubbed>`. |

The shared (root) log directory is host-level: its lines are sampled into anomaly groups
that reach `fleet_snapshot` / `fleet_status` without a profile attribution. The token
grammar is deliberately small — `t_<8hex>`, `deleg_<8hex>`, `kb_<8hex>` / `task_<8hex>`,
and `YYYYMMDD_HHMMSS_<8hex>` session ids. The exact pattern is
`deleg_[0-9a-fA-F]{8}`, `t_[0-9a-fA-F]{8}`, `[0-9]{8}_[0-9]{6}_[0-9a-fA-F]{8}` and
`(?:kb|task)_[0-9a-fA-F]{8}`, each anchored by `(?<![A-Za-z0-9_])` / `(?![A-Za-z0-9_])`
so it matches only whole identifier tokens — timestamps, fingerprints, counts and the
64 KiB sample budget do not move. Logs read *inside* an allowlisted profile keep their
tokens (that prose belongs to the profile the client is allowed to read). Set the key to
`false` to restore the previous, unscrubbed samples; the residual this closes was the
accepted-then-closed shared-attribution channel from Q1b (FM-34b), not a new permission.

> **Design deviation, owner-approved.** Design Rev1 specified `logs.scrub_id_like`, default
> OFF. Owner ruling 2026-12-13 approved the stricter default (ON) and the final key name
> `logs.scrub_shared_ids`. The `false` override preserves the old behaviour for anyone who
> needs it.

## `sessions` (session history, DESIGN §5.9)

| key | type | default | meaning |
| --- | --- | --- | --- |
| `sessions.allow_profiles` | array of names | `[]` | **Allowlist for the whole tool surface.** A profile not named here is never resolved to a path, never opened, never enumerated and never aggregated. Empty means no profile is readable and every profile-scoped call denies. Literal names only — no wildcards, no prefix matching. The host-level `state.db` and `cron/` rows the host attributes to no profile participate under the literal name `"default"`. See [Profile scope](#profile-scope-fm-34a) below. |
| `sessions.default_limit` | integer | `30` | Page size when the caller omits `limit`. Must be ≥ 1 and ≤ `max_limit`. |
| `sessions.max_limit` | integer | `100` | Hard ceiling on page size (1–100; a config cannot raise it above the §5.9 ceiling). A larger `limit` is clamped and the effective value echoed. |
| `sessions.max_message_chars` | integer | `4000` | Per-message body cap for the default listing; longer bodies are cut and flagged. The **effective per-chunk cap** for `fleet_session_messages` content continuation is `min(4000, sessions.max_message_chars)`: 4000 is the hard ceiling, so lowering this value below 4000 lowers chunks and raising it above 4000 changes nothing. |
| `sessions.response_budget_bytes` | integer | `65536` | Per-response payload budget (1024–262144). Items are trimmed until the page fits; FM-44 continuation chunks are clamped to this same budget (zero-deliverable case answers `E_CONTENT_BUDGET_TRUNCATED`); the trailing keys and envelope are added on top of the budget (documented deviation, m3a-m4). |

### Content continuation (FM-44)

`sessions.max_message_chars` still caps the default listing, but it no longer ends the
story for a single message. `fleet_session_messages` accepts four optional arguments —
`message`, `content_offset`, `content_limit`, `content_token` — that switch the call from
a row page to chunked retrieval of **one** stored body. Omit them and the response is the
unchanged default listing, byte for byte.

- `message` is the `messages.id` the listing already reports. Inside an allow-listed
  profile, any other id — nonexistent, another session, or another profile's session —
  returns `E_NOT_FOUND` with state `unknown` (the ordinary message-level shape), never a
  `content_token`. A profile outside `sessions.allow_profiles` is denied exactly like a
  profile that does not exist: `E_NOT_FOUND` with state `unreachable` and an empty
  `source` (QA-001), so denied and unknown profiles are indistinguishable. The only
  existence signal any call leaks is the caller's own allowlist knowledge; the
  message-level `E_NOT_FOUND` says nothing beyond "not in this session of this allowed
  profile".
- Continuation is **fail-closed on row-page arguments**: `role`, `since`, `until`,
  `limit` and `max_chars` cannot be combined with `message` and are rejected with
  `E_PARSE` before any database is opened — never silently ignored. Content paging uses
  `content_offset`/`content_limit`, not `limit`; the only per-request size knob is
  `content_limit`. `order` alone is accepted-but-vacuous with `message`: a continuation
  response is exactly one row, so message-id ordering cannot change it.
- `content_offset` is a **code-point** offset into the *redacted* text, not the raw row:
  the whole stored body is redacted before the first slice, so a credential or path that
  straddles a chunk boundary is masked in the string that gets split. `content_limit`
  defaults to and can never exceed the effective per-chunk cap
  `min(4000, sessions.max_message_chars)`; larger values clamp and the echoed
  `content_limit` is the effective value. The **payload** (the `value` object) is
  byte-clamped to `sessions.response_budget_bytes`: a chunk that would not fit is
  clamped by bytes on a code-point boundary and the remainder is served from
  `next_content_offset`. The fully serialized response is that payload plus the envelope
  and trailing protocol keys, so it may exceed the nominal payload budget by that
  bounded overhead (well under 1 KiB for this response shape) — still far below the
  256 KiB hard cap. If the row's metadata alone leaves room for no code point at all,
  the response is `E_CONTENT_BUDGET_TRUNCATED` with an empty chunk and a non-null
  `next_content_offset`: raise `sessions.response_budget_bytes` instead of re-requesting
  the same offset (lowering `content_limit` cannot help here — the row's metadata alone
  already exhausts the budget).
- `content_token` is a 16-hex sha256 prefix over the **publishable, fully-redacted**
  representation — the same domain-tagged (`fm44-redacted-v1`) string the chunks are
  sliced from, never the raw row. Two bodies that differ only inside a masked secret
  publish the same token and the same chunk; a visible edit or a change to the redaction
  patterns publishes a different one. Echo it back on the next chunk: a mismatch returns
  `E_CONTENT_STALE` and the client must restart at offset 0 with a fresh token. Any other
  16-hex value — including a token from the old raw-row basis — is a mismatch, and a
  shorter or non-hex token is rejected as `E_PARSE`. A withheld tool-role body returns
  `E_CONTENT_WITHHELD` with no chunk and no token.
- `message` metadata keeps the ids, role, timestamp and tool-call **name/id**; it omits
  `tool_calls[].args` previews entirely. The default listing is the metadata source for
  tool-call arguments, so a continuation response never carries a second, differently
  capped view of them.

Continuation returns the full **stored** range. It is not "original Telegram message
recovery": whatever Telegram sent but did not persist (and whatever compaction rewrote)
is out of scope. Row pagination (`has_more`/`next_cursor`) and content pagination
(`has_more_content`/`next_content_offset`) are separate fields and are never conflated.

Profile names must match the directory grammar: start alphanumeric, then letters,
digits, `.`, `_` or `-`, at most 64 characters. A name that cannot be a single
directory component can never be allow-listed, which keeps the allowlist from becoming
a path-traversal hole.

```json
{
  "homes": ["/Users/me/.hermes"],
  "sessions": { "allow_profiles": ["maint-lead", "ops"] }
}
```

With that config every tool can read `maint-lead` and `ops` and nothing else.

### Profile scope (FM-34a)

`sessions.allow_profiles` is a **read-time gate, not an output filter**. The collectors build
one `ProfileGate` from the list and apply it *before* target selection, file open and
aggregation, so a profile outside the list is **completely undetectable**: it cannot be
observed through names, ids, log lines, goals, cron jobs, gateway locks, usage totals,
counts, hidden-counts, aggregate deltas, error codes, evidence paths or related links.

- **Unified deny.** A profile outside the list and a profile that does not exist produce a
  byte-identical rejection envelope (`E_NOT_FOUND`, state `unreachable`, empty `source`).
  `E_FORBIDDEN` is no longer used for profiles; it is reserved for board policy
  (`boards.include`) and unreadable configuration.
- **Filters are not an oracle either.** A `profile` filter (`fleet_sessions`,
  `fleet_workers`, `fleet_usage`, …) resolves only against an allowlisted name. Anything
  else — a hidden profile, a typo, a profile that never existed — gets the ordinary empty
  page: no row can match, the name never reaches the SQL, and neither `filters.profile` nor
  the board's `profile_filter` echoes it, so the two cases are byte-identical. Filtering by
  an allowlisted name still selects its rows. A `fleet_tasks` `assignee` that names a hidden
  profile matches nothing; the echoed `filters.assignee` is the caller's own string, which
  carries no information the caller did not already have.
- **Empty list denies everything**, including host-level rows. The default profile
  participates in the list under the literal name `default`: the host-level
  `<home>/state.db` (sessions and goals), `<home>/cron/` (job ids, `profiles_scanned`,
  `absent`) and the `state_db_bytes`/`state_db_wal_bytes` sizes in `resources.usage` are
  read only when `default` is listed. Denied, they answer the ordinary empty page — state
  `empty`, no rows, no files, no `profiles_scanned` entry and no `<root>` attribution — the
  same answer as a home that has neither store. It is an empty read, never `E_NOT_FOUND`,
  because nothing was probed.
- **Ingestion-time log filtering.** Root/shared log lines that name an unlisted profile, or
  that carry profile-specific data that cannot be attributed to an allowlisted one, are
  dropped while reading — they never reach a total, an `occurrence_count` or a match count.
  Two matching rules, deliberately different: a log line is dropped on a bare **substring**
  match of a hidden name (over-dropping a shared line is the fail-closed direction), while
  a row's identity column is collapsed only on an **exact** name or an anchored
  `profile:NAME` / `profiles/NAME/` attribution. That way a hidden `ops` cannot blank an
  allowlisted `ops-backup` column, and a line `INFO ops-backup: ok` is still dropped.
  Residual: a shared line that references a hidden profile **only** by session id or goal
  key, without ever spelling its name, survives this filter. Closing that would need
  id-attribution joins against hidden stores, which the read-time gate deliberately does
  not perform; do not treat name-based log filtering as id-level containment.
- **Aggregates are scoped.** Usage, status counts and resource tallies are computed only over
  allowlisted profiles. In `resources.usage` the `profiles/` disk bucket is measured over
  allowlisted profiles only — a denied profile's directory *and* a `.deleted` tombstone are
  pruned from the walk, so their bytes are absent from that bucket and from `total_bytes`
  exactly as if the directory never existed. Host-level sections that carry no per-profile
  breakdown (`logs/`, `cache/`, the rest of the home) still describe the whole host.
- **Board identity fields collapse.** `assignee`, comment `author`, event `actor`, run
  `profile` and the `created_by`/`updated_by`/`task_assignee` columns become `null` when they
  name an unlisted profile — the exact shape of `unassigned`, with `profile_known: false` and
  no placeholder, flag or count.
- **Derived values fail closed too (Q1b).** A comment row whose `author` collapsed to hidden
  keeps its identity fields but publishes `chars: null` and `has_body: false`, and is excluded
  from the comment `total` and from the page `count`: length and existence are content-derived
  and would otherwise be an oracle. The hidden row still occupies a placeholder slot (its
  `id` and `created_at` stay on the wire so the cursor does not skip it) and `count` counts
  only visible rows, so `count <= total` always holds. Honest boundary: a client that counts
  the delivered rows can derive *how many* comments on a page were hidden
  (`len(comments) − count`) and sees the placeholder slot's `id`/`created_at`; what never
  leaks is the author, the text or its length (see the residual-boundaries item below).
  `fleet_task_detail` with `include_body` likewise
  collapses a body whose text names or attributes **only** hidden subjects to the *exact*
  absent-body shape — `body` and `body_chars: 0`, `has_body: false`, no `body_omitted` /
  withheld marker, no explanatory clause — so "a hidden body exists" is indistinguishable
  from "no body". A mixed body that also names an allowed profile keeps the ordinary
  explicit `include_body` behaviour (redacted, emitted).
- **Evidence paths are placeholdered (Q1b).** Any emitted string carrying a
  `profiles/<name>/` segment whose name the gate denies is rewritten to
  `profiles/<redacted>/` at the tool boundary — findings evidence, error strings and every
  other payload — with the rest of the path preserved. A *bare* hidden name that is not a
  path segment is free text and is not rewritten.
- **Residual boundaries of the gate (Q1b, documented as-is).** This gating is defense in
  depth for a board-scoped monitor, **not complete permission separation**. Known channels
  that stay outside it: (i) *bare* hidden names inside free text (titles, plans, mixed
  bodies) — the general text scanner stays the unimplemented Plan A; (ii) envelope
  `source`/`reason` strings are built before the value redactor runs, so an operator who
  points a configured `home` at a path that itself contains `profiles/<denied>` would see
  that name in those two envelope fields (in normal per-host `~/.hermes` layouts no db path
  carries a `profiles/` segment); (iii) `backend_id` of a heartbeat row with a *visible*
  `profile` is emitted verbatim even if it embeds a hidden name — the drop rule covers
  unattributable (`profile: null`) rows only; (iv) placeholder comment slots keep their
  `id`/`created_at` and per-page position for cursor stability, so the hidden-row count of a
  page is derivable (bullet above); (v) size-budget markers (`body_omitted`,
  `*_dropped`, `truncated_reason`) disclose that content exists beyond a byte budget — a
  pre-Q1b budget property that never exposes a hidden subject's text or length.
- **Unattributable gateway rows are dropped (Q1b).** A heartbeat row with a `NULL` profile
  column whose `backend_id` casefold-mentions a denied profile, and a legacy flat
  `gateway_state.json` platform-map entry whose key or entry names one, are omitted entirely
  — never emitted as `profile: unknown`.
- **Removed fields.** The legacy `profile_activity_hidden` and `profile_activity_note`
  hidden-count fields are gone: a count of withheld profiles is itself an oracle.
- **Auditable.** `config_echo.sessions.allow_profiles` publishes the effective list, so the
  gate in force can be read from the response.
- **Host-level liveness stays its own scope.** Host CPU/memory/disk totals, uptime and gateway
  process liveness (`gateway.pid`) remain visible even when `default` is not listed, because
  they describe the machine, not a profile. They never carry hidden-profile detail, counts or
  a per-profile breakdown. `gateway.state.active_agents` is likewise an **ungated host-level
  count**: it is not per-profile and does not identify any profile. One named carve-out: when
  `default` is denied, the default profile's root `state.db`/`state.db-wal` files still count
  toward the filesystem-wide `other_bytes`/`total_bytes` disk walk (host disk totals describe
  the filesystem). The per-file `state_db_bytes`/`state_db_wal_bytes` fields are `None` in
  that case, and no per-profile breakdown is produced.
- **Aggregate deltas remain a documented residual (C5).** `gateway.state.active_agents` and
  the byte totals are non-attributable but *countable*: comparing two snapshots can reveal
  that some hidden activity happened (one agent more, some bytes more) without naming it.
  This is accepted and documented rather than clamped — clamping would make the host figures
  lie — and is a known residual of the Q1 series.
- **A home is a trust root (residual).** A `homes:` entry that points directly at a profile
  directory is read as that profile, so configuring such a home is equivalent to allowlisting
  it. The allowlist scopes the profiles *within* a trusted home; it does not defend a home you
  chose to point at a specific profile directory.
- **Free text is not content-scanned (accepted residual, Plan A).** Board prose — task titles,
  task bodies, comment bodies, event summaries — is **not** scanned for hidden names. If an
  allowlisted board's text literally spells a hidden profile, that prose is returned as board
  content: `include_body` (or `kanban.include_comment_body`) is the *explicit* permission for
  that body text, and mixed bodies keep it. Such prose may therefore carry arbitrary
  non-allowlisted information, including names, ids and secrets that happen to live in it.
  Content-scanning board text (the rejected "Plan B") stays unimplemented: it cannot be done
  without guessing which words are identifiers, and it would silently rewrite customer data.
  The one narrowing applied on top is **not** a scanner: a body whose only named subjects are
  hidden is unattributable and is collapsed to the absent-body shape (see "Derived values fail
  closed"). This is a narrow, owner-approved fail-closed default over the *whole* body — it
  does not detect, rewrite or redact names inside arbitrary prose, and a mixed body keeps its
  text. General free-text content scanning therefore remains the unimplemented Plan A; the
  task-detail gate is only the owner-approved collapse of non-permitted-subject-only bodies.
- **Shared log samples scrub id shapes (Q1b).** Root/shared log samples are host-level and
  carry no profile attribution, so bare session/goal-shaped tokens are rewritten to
  `<id:scrubbed>` by default (`logs.scrub_shared_ids`). Logs read inside an allowlisted
  profile keep their tokens. See the `logs` section above.

## `kanban` (dedicated kanban read API, DESIGN §6.7)

The kanban tools are advertised even when the board allowlist is empty; `boards.include`
still decides which boards exist for them, and an empty list means no board is readable.

| key | type | default | meaning |
| --- | --- | --- | --- |
| `kanban.enabled` | boolean | `true` | Feature switch for the dedicated kanban read tools (M3.2). `true` ships them advertised; `false` makes every kanban call answer `unknown`/`E_KANBAN_DISABLED` instead of hiding the tool. Board visibility is always `boards.include`. |
| `kanban.include_comment_body` | boolean | `false` | Whether comment listing returns body text when the call does not say otherwise. Off by default: comment rows carry `chars` and `has_body` but no `body`. An explicit `include_body` argument overrides this per call. |
| `kanban.comment_page_limit` | integer (`>= 1`) | `20` | Default page size for comment listing (the generic page default is 50). An explicit `limit` argument is honoured (up to the hard 500 cap); the body budget still applies. Values above 500 are clamped for the default page size. |
| `kanban.comment_body_budget_bytes` | integer (`>= 1`) | `32768` | Per-call ceiling on the total returned comment body characters (after redaction and `max_comment_chars` clipping) when bodies are requested. On exhaustion the rest of the page is omitted, `has_more` stays true, `next_cursor` anchors the last delivered row and `truncated_reason` contains `body_bytes`. It does **not** need to be at least `max_comment_chars`: one body larger than the whole budget is returned whole (never partially) so pagination always advances. Values above `1048576` (1 MiB) are clamped down at load time; the clamp is silent and only shrinks. |
| `kanban.max_comment_chars` | integer (`>= 1`) | `4000` | Per-comment cap (and task title/body cap) after redaction. A clipped comment keeps its post-redaction original length in `chars` and sets `body_truncated`; a clipped task body uses `body_chars`. |

Default comment rows still expose `chars` (post-redaction length) and `has_body`
(existence flag). Those are content-derived metadata by design, not body text: no `body`
key is present unless `include_body` (or `kanban.include_comment_body`) turns it on.

Every integer must be at least 1 (and `kanban.comment_body_budget_bytes` is clamped down to
at most `1048576`); unknown `kanban` keys are rejected with a `ConfigError`
naming the offending path (for example `$.kanban.comment_page_limit must be >= 1`).

The dedicated kanban API resolves **literal** board slugs only. `boards.include` entries
used by that API must match `[a-z0-9][a-z0-9._-]{0,63}`; fnmatch patterns, absolute
paths and `..` are rejected with a `ConfigError` (the snapshot reader keeps fnmatch
semantics, but a glob cannot name one database to page through).

## `fleet_info` (server self-identification, FM-35)

`fleet_info` takes no configuration and no arguments: it reports what the running process already
knows about itself. Nothing here is settable, and nothing in this section changes what any other
tool discloses.

| Field | Meaning |
| --- | --- |
| `fleetwatch_version` / `version_source` | The version of the imported `hermes-fleetwatch` distribution (`metadata`), or the package's static version (`static`), or `null` with `version_source: null`. |
| `build_kind` / `build_reason` | `git`, `wheel`, `frozen` (a `sys._MEIPASS` bundle) or `unknown`, with a short reason that never contains a path. |
| `commit_sha` / `dirty` | The commit and working-tree state **captured once at import** from the git tree the package lives in; `null` when there is no git tree (a wheel or frozen bundle reports no commit rather than a guessed SHA). A `git checkout` after start-up never changes them. |
| `started_at_epoch` / `started_at_iso` | The process/import instant in UTC, never the call time; always at or before the envelope's `read_at`, identical across calls and different after a restart. |
| `tool_count` / `tools_sha256` / `tools_schema_version` | A minimal fingerprint of the advertised tool set: the count, a SHA-256 over the sorted names and the envelope schema version. No schemas are embedded. |

This is **not** the gateway identity. `fleet_status` and `fleet_snapshot` report the monitored
gateway's `code_version`/`code_sha` from `gateway_state.json`; `fleet_info` reports the observer,
so a drifted monitor cannot be mistaken for a drifted gateway. The tool is server-scoped, which is
why it stays outside the profile/board permission gate: "denied" and "absent" remain
indistinguishable there, and the other tools' allow-gating is untouched.

When neither a version nor a recognised build kind can be observed, the document is `unknown` with
`E_VERSION_UNAVAILABLE` and the reason is repeated in `build_reason`; every unobservable fact is
`null`, never fabricated. The response is a handful of scalars, well under 2 KB, and carries no
absolute path, user name, profile/board name or credential (asserted in `tests/test_fleet_info.py`).
