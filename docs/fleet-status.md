# `fleet_status` operational layer (M3.1b)

`fleet_status` answers four owner questions per node, using only evidence the shipped
collectors already produce: **is the host reachable, is the gateway alive and which build
is it, which profiles exist, and what is each agent doing?**

Nothing here adds a probe, a signal, a write, a subprocess or a privileged read. Every
field is a projection of `collect_gateway`, `collect_profiles`, `collect_state`,
`collect_kanban`, `collect_logs`, `collect_sessions` and the per-profile
`runtime/active_sessions.json` file. The one exception is the agent-row activity/archived
read, declared under *Direct-evidence exception* below.

FM-31f: the legacy `state`/`signals` row keys aggregate the same health-voting set as
`host_state` — by-design platform skips vote in neither, so row state, host state and
the tool envelope never disagree.

Row keys are additive over the pre-M3.1b set — `node`, `home`, `state`, `signals`,
`boards`, `profiles`, `profiles_state`, `verdicts` keep their name, meaning and nesting:

| key | meaning |
| --- | --- |
| `host` | node hostname (`NodeIdentity.hostname`, `unknown` when absent) — the M4 remote-node hook; a remote node keeps the same row shape and only `name`/`home` differ |
| `host_state` | worst of the host's signal states, same vocabulary as `state`; envelopes carrying `E_PLATFORM_UNSUPPORTED` on the whitelisted OS-channel signals (`dispatch_guard.worker_env`, `resources.cpu`) are not-applicable readings and are excluded — a genuine probe failure never uses that code (FM-31f) |
| `host_reason` | `{code, reason, last_good_at}`; `code` is `null` iff `host_state` is `ok`/`empty` |
| `gateway_verdict` | `{state, alive, pid, version, version_state, per_gateway, mode, reason_code, reason}` from the gateway consensus, never a second probe |
| `profile_activity` | one row per **allowlisted** profile (see scoping below): `profile`, `activity`, `state`, `session_count`, `session_ids`, `read_at`, `age_s`, `reason_code`, `reason` |
| `profile_activity_hidden` | count of profiles on this node whose detail rows were withheld by `sessions.allow_profiles` (FM-31f); names are never exposed |
| `profile_activity_note` | human-readable hidden-count note; empty when nothing was hidden |
| `agents` | agent rows at node + profile + session granularity (see below), for allowlisted profiles only |
| `agents_total` | rows computed for allowlisted profiles before `thresholds.agents_limit` clipped the page |
| `agents_shown` | rows actually serialized (equals `len(agents)`) |
| `agents_state` | `ok` \| `empty` \| `unreachable` \| `unknown` — an empty list is never a verified-empty fleet. The verdict reads the **full scoped set before the page cap**, and derives from data readability only: an unhealthy `host_state` (missing install-id, a degraded unrelated channel) with a readable `state.db` still reports per its rows, because hostname acquisition and health judgement are different signals. `empty` requires that at least one allowlisted profile actually exists on the node; when `sessions.allow_profiles` shares no name with the node inventory — the default-deny out-of-the-box state — nothing was examined and the node reports `unknown` (FM-31f) |
| `agents_truncated` | true when `thresholds.agents_limit` clipped the list; `agents` is always emitted in that rank (running > waiting > stalled > unknown > stopped, then freshest activity, then deterministic `(profile, session_id)`), so actionable rows survive the cap (FM-31f) |
| `agents_truncated_reason` | `E_AGENT_LIMIT_TRUNCATED` when clipped, `null` otherwise |
| `agents_next_action` | guidance to page the full allow-scoped set via `fleet_agents` when truncated; empty otherwise |

`profiles_state` is untouched. The gateway-level profile **inventory** (`profiles`,
issue #6) deliberately names every profile on the host and is not governed by
`sessions.allow_profiles`; only the session-derived **detail rows** are. Detail rows,
their counts, reasons and notes never name a profile outside
`sessions.allow_profiles`, and a denied profile's `state.db` is not opened at all.

## Agent rows

An agent row exists for every session seen in the profile's `sessions` table inside
`thresholds.agent_activity_window_s` (default 86400), for every session id listed in
`runtime/active_sessions.json`, and for goals/loops that carry no session id (then
`session_id` is `null` and `profile` still names the owner). Each row carries `node`,
`host`, `profile`, `session_id`, `state`, `why`, `reason_code`, `reason`,
`last_activity_ts`, `last_activity_age_s`, `last_activity_source`, `last_activity_code`,
`active_goal`, `active_loop`, `active_tasks`, `barrier`, `archived`.

`last_activity_ts` is RFC3339 UTC on the wire and epoch internally. The chain is
`sessions.effective_activity_at` → `goal.last_turn_at` → `loop.last_tick_at` → `null` with
`E_LAST_ACTIVITY_UNAVAILABLE`. It is **never** estimated; `last_activity_age_s` is clamped
at 0, and `waiting_until` is compared to the read clock numerically (raw float), never as a
string.

## Direct-evidence exception

`state.db` is the single documented exception to envelopes-only aggregation. No collector
publishes session activity — `NodeSnapshot` has no `sessions` section — so agent rows read
`sessions.started_at`, `last_activity_at` and `archived` directly from each profile's
`state.db` via `core.sqlite_ro.read_db`: **SELECT-only, opened `mode=ro`** on the §3.4
ladder, with no write path in this module. It is the same
`COALESCE(last_activity_at, started_at)` activity that `core/sessions.py:1225` already
ships (and the same `archived` column it shapes at `:1230`), not a second query contract;
`core/sessions.py` remains the full-history collector (pagination, messages, search) and is
deliberately out of this path. Every other field on the row is a projection of an envelope
the collectors already published, and an unreadable database is `unknown`, never `stopped`.

## State → required evidence

| state | required evidence | code |
| --- | --- | --- |
| `unknown` | R0: a section the verdict needs is unreadable, or a clock the rule needs is missing | `E_GOAL_SECTION_UNREADABLE`, `E_LOOP_SECTION_UNREADABLE`, `E_TASK_INDEX_UNREADABLE`, `E_ACTIVITY_UNAVAILABLE`, `E_GOAL_CLOCK_MISSING`, `E_LOOP_CLOCK_MISSING`, `E_AGENT_EVIDENCE_INSUFFICIENT` |
| `stalled` | R1: active goal idle > `agent_goal_stall_s` with no future deadline and no live `waiting_on_pid`; `waiting_until` passed by more than `agent_barrier_grace_s`; a wait with no backing at all; loop ≥ 3 × `loop_ticker_s` overdue | `E_GOAL_IDLE`, `E_WAIT_BARRIER_EXPIRED`, `E_WAIT_UNBACKED`, `E_LOOP_OVERDUE` |
| `waiting` | R2: a future `waiting_until` (raw float), **or** a live `waiting_on_pid`, **or** a free-text `waiting_reason` with `waiting_since` inside `agent_barrier_grace_s` | `E_WAIT_SCHEDULED`, `E_WAIT_ON_PROCESS`, `E_WAIT_GRACE` |
| `running` | R3: the session id is in `active_sessions.json` (mechanical), or an active goal's last turn is inside the stall window, or a loop tick is inside 3 × `loop_ticker_s`, or a live task worker pid | `null` |
| `stopped` | R4: archived session, **or** every attached goal/loop is paused/terminal, **or** not in `active_sessions` + `last_activity_age_s` > `agent_stop_s` + no active work + no live pid — i.e. positive proof nothing should run | `E_ARCHIVED_SESSION`, `E_WORK_INACTIVE`, `E_REASON_STALE` |
| `stopped`/`unknown` | R5 fallback `UNK_NO_RULE` — a spec bug; asserted absent for well-formed evidence in the test suite | `E_REASON_UNKNOWN` |

Two cells the table compresses, spelled out so the contract matches the code:

- **`archived` is checked before R1.** An archived session whose goal is also idle past
  `agent_goal_stall_s` resolves `stopped`/`E_ARCHIVED_SESSION`, never `stalled`: the archive
  is the stronger proof that nothing should run, and it precedes activity.
- **`STOP_INACTIVE_WORK` is the third R4 path.** Every goal/loop attached to the session
  being paused/terminal is positive proof on its own — it needs no `agent_stop_s` horizon and
  no absence from `active_sessions`, and it outranks activity age.

Rules are ordered R0 → R5; a row that matches no rule falls to R5 `unknown` with
`E_REASON_UNKNOWN` rather than an invented verdict. `unknown` and `stopped` are never
conflated: an unreadable `state.db`, a missing `active_sessions.json`, or a missing clock
always produces `unknown`, while `stopped` needs affirmative evidence that nothing should
be running.

## Configuration

| key | default | meaning |
| --- | --- | --- |
| `thresholds.agent_activity_window_s` | `86400` | session lookback for agent rows; must exceed `agent_stop_s` or a stopped session leaves the surface before it can be reported |
| `thresholds.agent_stop_s` | `3600` | zero-activity horizon that, together with absence from `active_sessions` and no live pid, is the only path to `stopped` |
| `thresholds.agent_goal_stall_s` | `3600` | agent-row goal idle bound for `stalled` |
| `thresholds.agent_barrier_grace_s` | `200` | grace for an expired `waiting_until` and for a free-text `waiting_reason` |
| `thresholds.agents_limit` | `200` | hard cap on agent rows per node; sets `agents_truncated` |

The existing `goal_stall_s` (900) and `barrier_grace_s` (120) findings thresholds are
unchanged: the agent-row bounds are separate keys so the operational layer can be tuned
without moving finding severity.

## Where it lives

- Verdict machine and row assembly: `core/ops_view.py` — R0 at :456/:480, R1 at :507,
  R2 at :576, R3 at :607, R4 at :661/:681, R5 at :697, `_backed_wait` at :418,
  `_last_activity` at :972, `_agent_row` at :991, gateway projection at :159.
- Row wiring: `mcp_server/tools.py` — `build_ops_view` call at :316, new keys at :317-325.
- Threshold defaults: `core/config.py` :143-147, `to_dict` at :170-172, allow-list at
  :459-464.
- Envelope-legal reason codes: `core/__init__.py` `ERROR_STATES`; row-only codes (including
  the `stalled` outcomes) live in `core.ops_view.AGENT_REASON_CODES`.
