# Kanban tools: `fleet_boards`, `fleet_tasks`, `fleet_task_detail`, `fleet_task_comments`, `fleet_task_events`, `fleet_workers`

The kanban surface is read-only: it opens a board's `kanban.db` through the copy tier of
`core/sqlite_ro.py`, selected with `prefer="copy"`. The database and its `-wal` sidecar (and
`-shm`, if one is already there) are copied into a private temporary directory and every query
runs against that copy. The live file is never opened — not even with a `mode=ro` handle, which
SQLite is allowed to back with a `-shm` it creates in the board directory. So a read here
creates no `-shm` and no `-wal` next to the board and never runs a statement that writes; the
copy carries the `-wal`, so a live writer's committed rows are visible, at worst one checkpoint
behind. A board file larger than `poll.copy_small_max_bytes` is not copied (the copy is for
kanban-class files): the row reports `E_LOCK_ABSENT_RO_FAIL` instead.

Every tool here is advertised on the stdio and the HTTP transport from the same registry
(`mcp_server/tools.py` + `mcp_server/server.py`), so their names, descriptions and input
schemas are identical on both. All of them declare `readOnlyHint: true`; a client that treats
tools without the hint as write actions (ChatGPT) sees them as reads.

## Scope: the allowlist is the whole story

`boards.include` is the set of boards these tools may name. Entries must be **literal slugs**
(`[a-z0-9][a-z0-9._-]{0,63}`): a glob, an absolute path or `..` is a configuration error
rather than an empty result, because the tool resolves a slug to one database directory and
cannot do that for a pattern. `boards.exclude` is subtracted first and wins over an include
match, so an excluded board is never resolved, read, counted or echoed.

An empty `boards.include` means **no board at all**. Nothing falls back to "every directory
under `kanban/boards`".

| situation | envelope |
| --- | --- |
| board not named by `boards.include` (or named by `boards.exclude`) | `state="unreachable"`, `code="E_FORBIDDEN"` |
| allowlisted board, but no `kanban.db` in the allowlisted home(s) | `state="unreachable"`, `code="E_NOT_FOUND"` |
| allowlisted board whose `kanban.db` exists but cannot be read | `state="unreachable"`, `code="E_UNAVAILABLE"` |
| allowlisted board present in more than one home, `fleet_tasks` | `state="unknown"`, `code="E_KANBAN_SCOPE_AMBIGUOUS"` |
| allowlisted board present in more than one home, `fleet_boards` | the slug is listed **once**, under the first home in `cfg.homes` order, with `duplicate_homes: true` |
| allowlisted board present in more than one home, `fleet_workers` | one entry **per home**, each tagged `duplicate_homes: true`; claims are never merged |
| board read successfully, no task matched the page/filter | `state="empty"`, no code |
| `kanban.enabled=false` | `state="unknown"`, `code="E_KANBAN_DISABLED"` |

`E_FORBIDDEN` uses one wording for every non-allowlisted slug. It never says whether a
directory of that name exists, so a caller cannot use the tool to probe the filesystem.

### Missing is not empty

A board that cannot be read keeps its place in the answer:

* `fleet_boards` returns a **row** for it with `state="unreachable"` and the code, and the
  envelope carries the worst row state and its code. It never returns `boards: []` to stand
  in for a failed read.
* `fleet_tasks` returns `tasks: []` **with** `state="unreachable"` and a code. An empty
  `tasks` list alone only ever means "read succeeded, nothing matched".

Counts follow the same rule. A `fleet_boards` row that could not be read reports
`task_count: null` and `counts_by_status: null` — never `0` and never `{}`. `0` and `{}` mean
something specific: a read succeeded and the board really holds no tasks, or none in that
status. `last_activity_at` is `null` for an unread board for the same reason (a board may also
be read successfully and still have no timestamp). A reader can therefore tell "no tasks" from
"could not look" without consulting `state`, and the two facts can never be confused by a
client that only reads the numeric fields.

`state="empty"` on the `fleet_boards` **envelope** therefore means exactly one thing: the
allowlist itself is empty, so zero boards were read — a successful read of nothing, not a
failure and not a hidden board. A row may have `state="empty"` (the board was read and holds no
tasks); that per-row state describes the board, while the envelope describes the read. An
allowlist that names boards which all exist and are all empty is therefore `state="ok"` with
one `state="empty"` row per board: the reads happened.

## `fleet_boards`

No arguments. One row per allowlisted board:

| field | meaning |
| --- | --- |
| `host` | identity block for the home that owns the board: `node_id` (the legacy string — boards keep its pre-existing `noversion` tail until Phase B), `install_id`, `hostname`, `node_key`, `node_key_scope` (`node_key` + the `home` basename), `home_rel`, `version_segment`, `durable`, `provisional` and `ambiguous` (FM-39 Phase A) |
| `home` | the Hermes home the board was found under |
| `profile` | the home directory's name (how a profile home is usually labelled) |
| `board` | the board slug |
| `workspace` | the board directory the reader resolved |
| `db_present` | whether `kanban.db` exists for that board |
| `state`, `code`, `reason` | this board's own availability, before the envelope aggregates it |
| `counts_by_status` | task counts keyed by `lower(trim(status))`, so `"Ready "` and `"ready"` both count as `ready`; `null` when the row could not be read |
| `task_count` | total tasks, including any status the vocabulary does not know; `null` when the row could not be read |
| `last_activity_at` | newest timestamp the board itself records (tasks, events, comments); `null` when unknown or not read |
| `duplicate_homes` | `true` when the same slug also exists under another included home (the row describes the first one in `cfg.homes` order; the slug is never repeated) |
| `tier` | which read tier served the snapshot: always `copy` for this tool (the copy tier above), or `null` when the board could not be read |

`last_activity_at` is derived from rows, never from a file mtime: a writer that touches the
database without committing is not activity. It is `null` when the board was read
successfully and records no timestamp at all — an empty board, not an unreadable one.

The envelope state is the worst row state (`unreachable` beats `unknown` beats `ok`); `empty`
is a per-row state and is not part of that ordering, so a non-empty allowlist of empty boards
aggregates to `ok` (the rows are the answer, each with its own `state`). When rows are mixed,
the code and reason come from a row with that worst state. The value also carries `allowlist`
(the distinct slugs actually resolved, after `exclude`), `count`, `truncated` and `dropped`.

### Duplicate homes

A board slug can exist under two homes — the blue-green case: `profiles/a/kanban/boards/x` and
`profiles/b/kanban/boards/x` both exist. `fleet_tasks` and `fleet_task_detail` read a board by
slug and cannot know which copy the caller meant, so they refuse with
`E_KANBAN_SCOPE_AMBIGUOUS` instead of picking one. `fleet_workers` is the exception: it lists one
entry per home, because a claim belongs to the copy that recorded it.

The inventory must not lose the board over that ambiguity, so `fleet_boards` keeps one row: **the
first home in `cfg.homes` order that holds the slug**, with `duplicate_homes: true`. Resolution
stops there — the row describes that home only. Two consequences follow and are deliberate:

- If the first home's board directory has no `kanban.db` but a later duplicate home has one, the
  row keeps the first home, reports `db_present: false`, `state: unreachable`,
  `code: E_NOT_FOUND`, and `task_count`/`counts_by_status`/`last_activity_at` stay `null`. The
  later copy's database is not read for that row, and the counts are hidden rather than borrowed.
- `allowlist` names the slug once. Both homes are real; the flag says the row is one resolution of
  two, not that the board is unusual, and not that the other copy is empty.

## `fleet_tasks`

| argument | meaning |
| --- | --- |
| `board` (required) | allowlisted board slug |
| `status` | exact status, compared case-insensitively after trimming |
| `assignee` | exact assignee (no substring or pattern match) |
| `limit` | rows per page: default `100`, hard cap `500` |
| `offset` | rows to skip, newest first |

Rows are ordered newest first (`created_at`, then `id`) and carry `id`, `title`, `status`,
`assignee`, `created_by`, `priority`, `created_at`, `started_at`, `completed_at` and
`last_heartbeat_at`. Titles are redacted with the same `redact_text` pass as every other
free-text field and capped like a task detail title; `title_chars` is the length **after**
redaction.

### Paging

`offset` is an integer, not a cursor: a repeated call with the same arguments returns the same
page. `has_more` and `next_offset` are the continuation contract — `next_offset` is `null`
when there is nothing left. There are no opaque cursors and no fingerprint in the payload, so
a client may page with plain integers.

### Paging contract status

This integer-`offset` scheme is the **shipped operational contract** (owner ruling, 2026-12-12)
for the kanban tools that page — `fleet_tasks`, `fleet_task_comments` and `fleet_task_events`.
Its guarantees are the ones stated in this file: the same arguments return the same page;
`has_more`/`next_offset` are the only continuation tokens; rows the 65,536-byte guard withholds
are counted (`dropped`) and stay reachable at `next_offset`; a row too large to deliver at any
offset is skipped, named and counted (`oversized_skipped`) so every `has_more` walk terminates;
and `offset` is validated at the tool boundary (below `0` is rejected), never silently repositioned.
`fleet_boards`, `fleet_task_detail` and `fleet_workers` return one bounded document with no
continuation token.

The opaque, revision-bound keyset cursor described in DESIGN §6.7.4 is the **future target
design, not this contract**: no shipped tool accepts or returns a cursor today. A migration to
keyset is planned for M4 and must be additive — a new `cursor` field beside the existing
`offset`, an old-offset compatibility window, and a dual-read phase — with no breaking change
for existing clients. Until that ships, this document is the authority for paging behaviour,
and `E_CURSOR_INVALID` on cursor tamper is a property of the future keyset path rather than of
today's offset tools.

### Limit, cap and budget

`limit` above `500` is **clamped**, not an error: `limit` reports what was applied,
`limit_requested` what was asked for, and `limit_clamped` / `truncated` are `true`. A `limit`
below 1 is an error (`E_PARSE` at the tool boundary).

The response is additionally bounded to **65,536 bytes** of rows (the same shape as the
`fleet_session_messages` comment budget, issue #18): rows are added newest first until the
next row would exceed the budget. When that happens the answer is still a success
(`state="ok"`) and says so — `truncated: true`, `dropped` names how many of the selected rows
did not fit, and the envelope code is `E_KANBAN_LIMIT_TRUNCATED`. `next_offset` always points
past the rows that were returned, so paging resumes exactly after the last delivered row
instead of re-reading the dropped tail.

### Envelope fields

`filters` echoes the normalised status/assignee, `revision` carries the snapshot fingerprint
(`tasks`, `tasks_max_created_at`, `events_max_id`, `comments_max_id`), `tier` is the read tier
serving the page — always `copy`, as above — and `read_at` is the snapshot instant (also on the
envelope).

## `fleet_task_detail`

| argument | meaning |
| --- | --- |
| `board` (required) | allowlisted board slug |
| `task_id` (required) | exact kanban task id, no glob or prefix match |

One task, one row. The board gate is `fleet_tasks`' gate, worded identically: a slug outside
`boards.include` is `E_FORBIDDEN` with the one policy sentence (existing and never-known slugs
answer the same way), an allowlisted slug that resolves under two homes is
`E_KANBAN_SCOPE_AMBIGUOUS`, an allowlisted board with no `kanban.db` is `E_NOT_FOUND`, and a
board that is present but unreadable is `E_UNAVAILABLE`. A `task_id` that is not on a readable
board is **`E_NOT_FOUND` with a task-not-found reason** — an explicit id answered with an empty
success would claim a row was read when it was not.

The row carries `id`, `title`, `status`, `assignee`, `created_by`, `priority`, `created_at`,
`started_at`, `completed_at`, `last_heartbeat_at`, `updated_at` (the newest of those stamps; the
live schema has no such column) and the `title_chars`/`title_truncated`/`has_body` flags. The
value adds `parents`/`children` (from `task_links`, the many-to-many edge table — the live schema
has no `parent_id` column) and `links_available`, plus `comment_count` and `event_count` as
**numbers only**. Comment bodies and event payloads belong to a later surface and are never
selected.

`parents` and `children` are **each capped at `TASK_DETAIL_LINK_LIMIT` (500) distinct ids per
direction**: `task_links` is many-to-many, so either side of one task can hold arbitrarily many
edges, and an uncapped list would let a synthetic board outgrow the budget guard on its own.
`parents_total`/`children_total` carry the full distinct counts the board holds,
`parents_truncated`/`children_truncated` say whether the cap fired, and
`parents_dropped`/`children_dropped` count the withheld ids — the `truncated`/`dropped` vocabulary
`fleet_tasks` uses — with a document-level `links_truncated` and `links_limit` echoing the cap.
When `links_available` is false the counts are `0` and the flags `false`, never `null`-looking.

The body is an excerpt: redacted first, then clipped to **`TASK_DETAIL_BODY_CHARS` (2,000)**
characters. `body_chars` is the post-redaction length, `body_truncated` says whether the clip
fired, and `body_budget_chars` repeats the budget so a reader does not have to guess. A
PEM-like block in the body comes out as `[REDACTED...]`, same as everywhere else.

The whole document is bounded by `TASK_DETAIL_BUDGET_BYTES` (**65,536**), and the bound holds by
construction, in this order: (1) the per-direction link cap above; (2) if the capped document
still exceeds the guard, the excerpt is withheld (`task.body: null`, `task.body_truncated: true`,
`body_omitted: true`) while the id, status and counts stay answerable; (3) if it *still* would not
fit, link ids are trimmed from the tail (the longer side first) and the `*_dropped` counts follow,
so the delivered document never exceeds 65,536 bytes. Either withholding step sets code
`E_KANBAN_LIMIT_TRUNCATED` with a reason naming what was withheld; `state` stays `ok` because the
read itself succeeded.

Counts are `null`, never `0`, when the board has no `task_comments`/`task_events` table — missing
is not empty. `tier` is always `copy`: the read uses the copy rung, never the live file.

## `fleet_task_comments`

| argument | meaning |
| --- | --- |
| `board` (required) | allowlisted board slug |
| `task_id` (required) | exact kanban task id, no glob or prefix match |
| `since` | inclusive lower bound on `created_at`, in unix seconds |
| `limit` | rows to return: default `100`, hard cap `500` (`limit_clamped` says when a larger ask was clamped) |
| `include_body` | **default `false`** — when false, no comment text is returned at all |
| `offset` | rows to skip, newest first; pass the previous page's `next_offset` |

One task's comments, **newest first** (`created_at DESC, id DESC` — `id` breaks a
`created_at` tie so a backfilled or imported row sorts by when it happened, not by when it was
written), the same direction and the same tie-break `fleet_tasks` pages in. The board gate, the
`E_NOT_FOUND`-for-unknown-task rule, the `E_KANBAN_SCOPE_AMBIGUOUS` duplicate-home refusal and
the `E_UNAVAILABLE` unreadable-board mapping are `fleet_task_detail`'s, worded identically.

### Paging

`limit` is a page size, not a cutoff. `has_more` and `next_offset` are the continuation contract,
the same plain-integer `offset` scheme [`fleet_tasks`](#fleet_tasks) publishes — no opaque
cursors, no fingerprint. `next_offset` always points past the rows actually delivered, including
rows the byte guard withheld from this page, so a caller that follows it to the end sees every
comment **exactly once** and `dropped` only ever counts what this page could not carry. The
terminal page carries `next_offset: null` and `has_more: false`; it carries
`E_KANBAN_LIMIT_TRUNCATED` only if that last page still withheld something (bodies, below).

**Walks always terminate.** A page that can deliver nothing still advances: when the only row
left at an offset is itself larger than the 65,536-byte guard, no offset could ever deliver it,
so it is *skipped* instead of repeated — `oversized_skipped` counts it, `skipped` names it
(`id`, `created_at`), and `next_offset` advances one past it even when `count` is `0`. That page
keeps `E_KANBAN_LIMIT_TRUNCATED` and its reason names the skipped id. Nothing is silently lost:
the union of delivered and skipped ids is the whole history, and a `while has_more` walk that
follows `next_offset` ends.

**Privacy default: bodies are OFF.** With `include_body: false` a row carries only
`id`, `author`, `created_at`, `chars` and `has_body` — `chars` is the **post-redaction
length** of the stored body, never the text itself. `include_body: true`
adds `body`: redacted with `redact_text` first (PEM private-key blocks, bearer tokens and
`ghp_`-style tokens come out masked), then clipped to **`TASK_COMMENT_BODY_CHARS` (2,000)**
characters with `body_truncated` set; `body_budget_chars` repeats the budget.

The document is bounded by the same **65,536-byte** guard the other kanban tools use, and the
withholding order is explicit: (1) if the document would exceed the guard, **every** body is
withheld (`body: null`, `body_omitted: true` on each row, `bodies_withheld: true` on the value)
while ids, authors and lengths stay answerable; (2) if it *still* would not fit, the oldest rows
of that page are trimmed until the delivered document fits, and `next_offset` resumes at the
first trimmed row — the trimmed rows are the next page, not a loss. The one exception is a row
that cannot fit *alone*: it is skipped and reported as above, because no offset could deliver
it. These steps set
`truncated`/`dropped`/`total` as `fleet_tasks` does (`count` is what was delivered, `total` the
full count under the same `since`) and code `E_KANBAN_LIMIT_TRUNCATED` with a reason naming what
was withheld; `state` stays `ok`. A page that withheld bodies keeps that code even when it is
the terminal page — the paging flags, not the code, say whether there is more history.

A task with genuinely no comments is `state="empty"` with a reason naming the board and task —
reading a board that has no comments is a successful read, not a missing row. A board whose
`task_comments` table is absent or missing a required column is refused with its
`E_SCHEMA_MISMATCH` code instead of an empty list (missing is not empty). An unreadable board is
`E_UNAVAILABLE`; a slug outside `boards.include` keeps the one policy sentence, whether the
board exists elsewhere or never did.

## `fleet_task_events`

| argument | meaning |
| --- | --- |
| `board` (required) | allowlisted board slug |
| `task_id` | optional exact task id; omitted reads the whole board's event log |
| `since` | inclusive lower bound on `created_at`, in unix seconds |
| `limit` | rows to return: default `100`, hard cap `500`; newest first |
| `offset` | rows to skip, newest first; pass the previous page's `next_offset` |

Event rows, newest first (`created_at DESC, id DESC`), reduced to what is safe to show. Each row
carries `id`, `task_id`, `type`, `actor`, `run_id`, `created_at` and a **filtered** `payload`.
**DB `kind` → wire `type`:** the row's `type` *is* the board's `kind` column, renamed only at the
wire boundary so the field does not read like a Python builtin.

The raw `payload` blob is never returned. Only small scalar keys observed on the live board are
kept — `actor`, `status`, `assignee`, `author`, `by`, `claimer`, `reviewer`, `profile`, `run_id`,
`exit_code`, `pid`, `parent_id`, `child_id`, `from`/`to`, `assigned_at`, `started_at`,
`expires`, `branch_name`, `workspace_kind`, `kind`, `len`, `manual`, `sticky`, `demoted`,
`failures`, `recurrences`, `shard`, `tenant`, `goal_mode`, `model_override`,
`provider_override`, `project_id`, `creator_task_id`, `from_decompose_of`, `parent`, `child`,
`implementer`, `source_status`, `trigger_outcome`, `termination_attempted`,
`effective_limit` — with string values redacted and clipped to 120 characters; three short
free-text keys (`error`, `reason`, `summary`) are redacted and clipped to 160 with
`payload_truncated` set. Non-scalar values (nested objects such as `worker_lost`,
arrays such as `parents`/`child_ids`, free text such as `worker_output`) are dropped, and every
key that did not survive is counted in `payload_omitted`. A row with no payload says
`payload: null, payload_present: false, payload_omitted: 0`; a payload that is not a JSON
object is withheld with `payload_present: true` and `payload_omitted: 1`. `actor` is a
*payload-derived* hint: the first of `actor`/`by`/`author`/`claimer`/`reviewer`/`assignee`
present as a short string, redacted, else `null` — the schema has no actor column and this tool
never invents one. Because `actor` is allowlisted, the key the hint reads first is also visible
in `payload` (redacted and clipped like every scalar), so a caller can see where the hint came
from.

`task_id` narrows to one task; a name that is not on the readable board is `E_NOT_FOUND` (not an
empty log), while a board or task with genuinely no events is `state="empty"` with a reason
naming what was read. `since`/`limit`/`offset` work exactly as in `fleet_task_comments`: the same
`created_at DESC, id DESC` order, the same `has_more`/`next_offset` continuation cursor, and the
65,536-byte guard trims the oldest rows off the tail of a page while `next_offset` points at the
first trimmed row — so a 1,201-event task is read in full, page by page, with `dropped` counting
only what one page could not carry. Walks always terminate here too: a single event larger than
the guard can never be delivered at any offset, so it is skipped-and-counted
(`oversized_skipped`; `skipped` names its `id`, `created_at` and a clipped `type`) and
`next_offset` advances past it, so no `count: 0` page ever repeats its own offset. `tier` is
always `copy`.

## `fleet_workers`

| argument | meaning |
| --- | --- |
| `board` | allowlisted board slug; omitted reads every allowlisted board |
| `profile` | exact run profile, compared case-insensitively after trimming |
| `limit` | open claims per board: default `100`, hard cap `500` |

`fleet_workers` answers "what does kanban record as currently claimed". It does **not** scan
processes, so it cannot prove a worker is alive, and it does not pretend to.

### What the live schema actually holds

The claim/lease data is on `task_runs`, not on `tasks`:

| column | what it is |
| --- | --- |
| `task_id`, `profile`, `step_key` | which task, which worker profile, which workflow step |
| `status` | `running` while the run is open; `completed`/`crashed`/`reclaimed`/`blocked`/`failed`/`gave_up` once closed |
| `claim_lock`, `claim_expires` | the run's lease token and expiry (may be `NULL` on old rows) |
| `worker_pid`, `worker_started_at` | the worker process the owner recorded (may be `NULL`) |
| `started_at`, `ended_at`, `last_heartbeat_at` | timestamps; `ended_at IS NULL` is the open-run test |
| `max_runtime_seconds`, `outcome`, `summary`, `error` | run bookkeeping, not returned here |

`tasks` in the same schema has an `assignee` column, but the live board leaves it `NULL` on every
row; it also has **no `claimed_at` and no `updated_at`**. Its `claim_lock`/`claim_expires`/
`worker_pid`/`worker_started_at`/`last_heartbeat_at` are the *task's* current binding, which is
why the identity-of-worker question is answered from `task_runs`. A board built from an older
template may have no `task_runs` table at all: that board reports `claim_basis: "no task_runs
table"` and an empty list, not a silent zero.

### Open, empty and unreachable

Each board gets its own entry in `boards[]` with `state`, `code`, `reason`, `host`, `home`,
`profile`, `board`, `duplicate_homes`, `claims`, `runs_total`, `runs_by_status`, `claim_basis`,
`profile_filter`, `last_claim_at` and `last_claim_age_s`. `profile_filter` is the profile the
rows were *actually* filtered by — `null` when no filter was asked for, and also `null` when the
board's `task_runs` has no `profile` column, because a filter that could not be applied is never
reported as applied:

- **A board that was read and has no open claim is `state: "empty"`** with a reason naming the
  board, the run history it was derived from and the claim basis — and, when a `profile` filter
  was applied, the profile the empty list was matched against (`… with 0 open claims matching
  profile='maint-lead' …`), so an empty answer never hides whose claims it is empty of. An empty
  board and a quiet board are different answers and are worded differently.
- **A board whose data cannot be read is `state: "unreachable"`** with its code
  (`E_UNAVAILABLE`, `E_NOT_FOUND`, `E_SCHEMA_MISMATCH`…). `claims: 0` there means "none could be
  listed", and the reason says so — the two are never conflated.
- A duplicated slug lists **one entry per home**, each read separately, each tagged
  `duplicate_homes: true`; claims are never merged across homes or boards.

Note: `install_id` and `node_key` identify **Hermes installation units** (one per profile home),
never physical machines — a single host can publish several node identities, and an installation
copied to another machine surfaces as `ambiguous`, not as a merged identity; neither value is a
physical-host key.

Each claim row carries `host` (node/install/hostname identity), `home`, `home_profile`, `board`,
`task_id`, `task_status`, `task_assignee`, `profile` with `profile_known`, `run_id`, `run_status`,
`run_outcome`, `step_key`, `claimed_at` (with `claimed_at_source`, always
`task_runs.started_at`), `claim_age_s`/`claim_stale`, `worker_pid`, `worker_started_at`,
`last_heartbeat_at` with `heartbeat_age_s`/`heartbeat_stale`, `claim_expires`/`claim_expired`,
`claim_lock_present`, `liveness` and `liveness_proven`. A row whose run recorded no profile says
`profile: null, profile_known: false` — it is not defaulted to a name it does not carry.

### Liveness

`liveness` is `claim_open`, and `liveness_proven` is always `false`: the record proves a dispatch
happened and (when timestamps exist) how old it is, not that the process behind it still exists.
The document carries `staleness` (the configured `heartbeat_stale_s` / `claim_stale_s` windows),
`last_claim_at`/`last_claim_age_s` for the whole answer, and a `liveness_caveat` string that says
this in one sentence. When a board's schema has no run timestamps, the ages are `null` and the
claim is still listed — an unmeasurable age is not a claim of health or of death.

## Configuration

```json
{
  "kanban": { "enabled": true },
  "boards": { "include": ["default", "release-notes"], "exclude": [] }
}
```

`kanban.enabled=false` disables both tools with `E_KANBAN_DISABLED` rather than letting them
silently answer with empty lists. The byte budget is a code constant
(`TASK_PAGE_BUDGET_BYTES`), documented above, not a config key; the comment-body budget in
`kanban.comment_body_budget_bytes` is a different surface and is unaffected.

## What is never read

No auth file (`~/.hermes/auth.json`), no `*.env`, no environment file of any kind: the tools
read only the SQLite board snapshot. Message bodies, comment bodies and results are not part
of these payloads: `fleet_tasks` returns the task projection, `fleet_task_detail` returns a
redacted body excerpt and never the comments or events themselves, and every free-text field any
of them returns passes through `redact_text`.
