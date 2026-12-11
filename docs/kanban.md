# Kanban tools: `fleet_boards` and `fleet_tasks`

The kanban surface is read-only: it opens a board's `kanban.db` through the copy tier of
`core/sqlite_ro.py`, selected with `prefer="copy"`. The database and its `-wal` sidecar (and
`-shm`, if one is already there) are copied into a private temporary directory and every query
runs against that copy. The live file is never opened — not even with a `mode=ro` handle, which
SQLite is allowed to back with a `-shm` it creates in the board directory. So a read here
creates no `-shm` and no `-wal` next to the board and never runs a statement that writes; the
copy carries the `-wal`, so a live writer's committed rows are visible, at worst one checkpoint
behind. A board file larger than `poll.copy_small_max_bytes` is not copied (the copy is for
kanban-class files): the row reports `E_LOCK_ABSENT_RO_FAIL` instead.

Both tools are advertised on the stdio and the HTTP transport from the same registry
(`mcp_server/tools.py` + `mcp_server/server.py`), so their names, descriptions and input
schemas are identical on both. Both declare `readOnlyHint: true`; a client that treats tools
without the hint as write actions (ChatGPT) sees them as reads.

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
| `host` | `node_id`, `install_id`, `hostname` and `durable` for the home that owns the board |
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
`profiles/b/kanban/boards/x` both exist. `fleet_tasks` cannot know which one the caller meant
and refuses with `E_KANBAN_SCOPE_AMBIGUOUS` instead of picking one. The inventory must not lose
the board over that ambiguity, so `fleet_boards` keeps one row: the first home in `cfg.homes`
order that holds the board, with `duplicate_homes: true`. The other home is not listed, and
`allowlist` names the slug once. Both homes are real; the flag says the row is one resolution of
two, not that the board is unusual.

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
of either payload; `fleet_tasks` returns the task projection, and every free-text field it
does return passes through `redact_text`.
