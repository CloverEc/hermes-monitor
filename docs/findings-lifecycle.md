# Findings lifecycle (M3.1c, FM-31c)

`fleet_findings` used to return one flat list in which a condition that had already cleared
looked exactly like one that is burning right now. Every finding now carries three additive
fields and the tool separates the three cases explicitly.

```json
{
  "status": "ongoing",
  "first_observed_ts": 1796578287,
  "last_observed_ts": 1796579100
}
```

`first_seen` / `last_seen` keep their M2a meaning: the poll clock of the run that emitted the
row. `first_observed_ts` / `last_observed_ts` are a different thing — the window the **cited
evidence itself** covers. They are `null` when no cited field is a clock. Nothing is
estimated, smoothed, or extrapolated.

## Contract

| `status` | when | meaning for a consumer |
| --- | --- | --- |
| `ongoing` | the rule's condition evaluates true now (verdict `firing`) | act on it |
| `resolved` | condition false now (`ok`) **and** every collector signal feeding that rule reports coverage `ok` or `empty` **and** read every one of its sources (`excluded_sources` absent or `0`) | the anomaly is gone and its absence is trustworthy |
| `indeterminate` | any feeding signal is `unreachable` / `unknown` / stale or missing, excluded an unreadable source (`excluded_sources > 0`), the verdict is `insufficient_evidence`, or the rule has no declared coverage contract | do **not** read this as "clear" |

The coverage half of the rule matters: an `ok` verdict is only as trustworthy as the sections
it was computed from. `claim_expired` reporting `ok` while `boards.main.tasks` is
`unreachable` means "no expired claim was *visible*", not "there is no expired claim", and it
is therefore reported as `indeterminate`. The same `ok` verdict with `tasks` in state `ok` or
`empty` is reported as `resolved`.

Coverage has a second, quieter failure mode: a collector can return `ok` after **skipping**
an input. `collect_state` reports `ok` when at least one `state.db` was readable, with
`1 state.db file(s) unreachable and excluded` in its reason; `collect_cron` reports nothing at
all about a `cron/` directory it could not list, because `Path.is_dir` cannot distinguish
"not installed" from "permission denied". Absence proved on a subset is not absence, so those
envelopes now carry `excluded_sources` (an additive envelope field; the state vocabulary is
unchanged) and the lifecycle gate treats them as untrusted: the verdict stays `ok`, the
`status` becomes `indeterminate`. This is the lifecycle-side guard for issue #11; making the
*envelopes themselves* degrade (`stale`/`unreachable` on a partial read) remains open there.

The feeding-signal contract per rule lives in `core.rules.RULE_COVERAGE`, and the shape is
enforced by `schema/core/finding.schema.json` (`firing` ⇒ `ongoing`, `ok` ⇒ `resolved` or
`indeterminate`, `insufficient_evidence` ⇒ `indeterminate`).

## Default view

`fleet_findings` returns every lifecycle status by default. Putting `indeterminate` rows behind
an `all_findings` flag would defeat the point of the status: a consumer that never passes the
flag cannot tell "nothing wrong" from "nobody could look", and the coverage-blind case —
`worker_stalled` evaluating `ok` while `boards.tasks` is unreachable — is exactly the case the
monitor exists to surface. Because every `ok` verdict is either `resolved` or `indeterminate`,
"keep all three statuses" also means "keep every row": the default view **is** the full view,
and `all_findings` is accepted for wire compatibility without changing the list. Filtering is
the caller's job, and the `status` field plus `counts` make it cheap.

## Why there is no history store

A "first seen / last seen" pair that survives restarts would require the monitor to write
state under `HERMES_HOME`, which is exactly what a read-only monitor must not do. The window
is therefore re-derived on every poll from the evidence the verdict already cites: a resolved
finding stays in the list (it is never deleted silently), but its window is the window of the
rows that are still being cited, not a journal of every poll in which it fired.

## Evidence-field mapping

Timestamps are read by **field name** from cited evidence; unknown keys are ignored, a bare
number is never guessed to be a timestamp, epochs before 2000-01-01 are rejected as
sentinels, and a deadline in the future is not an observation.

| Finding family | Cited evidence that carries the window |
| --- | --- |
| `worker_stalled`, `claim_expired`, `claim_overdue`, `stuck_in_blocked` | kanban task rows: `created_at`, `last_heartbeat_at`, `claim_expires`, `completed_at`, `last_turn_age_s` (task-detail / sessions evidence) |
| `unintended_worker`, `reclaim_storm`, `spawn_failed`, `auto_decompose_churn` | kanban task + event rows inside the retention window: `created_at`, `started_at`, `completed_at`, `ended_at` |
| `continuation_stalled`, `goal_stalled`, `wait_barrier_expired`, `goal_resume_failed` | goal rows: `last_turn_at` / `last_turn_age_s`, `waiting_since`, `waiting_until` / `waiting_until_age_s` |
| `loop_stalled`, `loop_exhausted` | loop rows: `last_tick_at` / `next_due_age_s`, `next_due_at` |
| `ticker_silent`, `scheduler_alive`, `scheduler_firing`, `job_outcomes` | cron ticker heartbeat + job rows: `last_heartbeat_at`, `content_age_s`, `next_run_age_s` |
| `unauthorized_claim`, `config_drift` | dispatch-guard rows: `created_at`, `started_at` |
| `worktree_orphan`, `worktree_lost`, `worktree_abnormal_cleanup`, `worktree_registry_stale` | worktree checkouts + registry entries: `created_at`, `started_at`, `completed_at` |

Two kinds of field are understood:

- **absolute** epochs — `last_heartbeat_at`, `claim_expires`, `created_at`, `started_at`,
  `completed_at`, `ended_at`, `last_turn_at`, `last_tick_at`, `next_due_at`,
  `waiting_since`, `waiting_until`;
- **relative** ages the collectors already precompute — `content_age_s`, `last_turn_age_s`,
  `waiting_until_age_s`, `next_due_age_s`, `next_run_age_s`, `age_s`, converted with the
  poll clock that produced the verdict (`now - age`).

When a family's evidence happens to carry none of these (for example a rule that only cites
a count), both timestamps stay `null` and the row is still listed.

## Response budget

Rows are ordered `ongoing` → `indeterminate` → `resolved`, so a `limit` cap reaches into the
cleared history first. That is an ordering guarantee, **not** a promise that a live problem can
never fall outside the response: `fleet_findings` does not page, and a cap smaller than the
number of ongoing + indeterminate rows returns a prefix. The cut is never silent — `counts`
tallies every row (per `state` and per `status`) before the cap is applied, `truncated: true`
says the list is a prefix, and `total` is the number of rows returned, so
`counts.ongoing + counts.indeterminate > total` is the signal that live rows were cut.

Resolved rows are included in the default view because dropping them would be silent evidence
deletion; the `counts` object carries both the per-`state` tallies and the per-`status` tallies
so a consumer can budget on the former without scanning every row.
