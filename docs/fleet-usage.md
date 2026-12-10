# Usage and agent inventory: `fleet_usage` and `fleet_agents`

Two read-only MCP tools answer "where did the tokens and the money go?" and "which agent
sessions existed in this window?" without opening a socket. Both aggregate the profile-scoped
`state.db` files that `sessions.allow_profiles` already permits, and both answer with the
DESIGN §3.2 envelope. This document is the operator-facing contract for DESIGN v0.8 §6.6.

## 1. Scope and data sources

- `fleet_usage` groups `session_model_usage` rows — one row per
  `(session, model, provider, base_url, billing_mode, task)` — into a requested dimension.
- `fleet_agents` lists `sessions` headers, optionally joining the usage ledger and the
  `async_delegations` table for per-agent counters and worker roll-ups.
- The scope is an **allowlist**, never a directory scan: with neither `profile` nor `profiles`
  the tools cover `sessions.allow_profiles`; a profile outside that list is refused with
  `E_FORBIDDEN` / state `unreachable`, exactly like the session tools. An empty allowlist
  refuses everything.
- Every database is opened `mode=ro`; the aggregator never writes, never calls a provider API,
  and never reads `auth.json`, `.env`, `task_json` payloads beyond `role`/`model`, or any
  credential-shaped string without running it through the shared redactor first.

## 2. `fleet_usage` contract

| parameter | meaning |
| --- | --- |
| `node` | fleet node name; defaults to the local node |
| `profile` / `profiles` | mutually exclusive scope, must be allow-listed |
| `period` | relative window (`today`, `7d`, `30d`, `month`, `all`; default `30d`); mutually exclusive with `since`/`until`. The applied window is always echoed in `period.label` |
| `since` / `until` | explicit window; `since` alone means "from then until now" |
| `group_by` | `profile`, `host`, `provider`, `model`, `day`, `task` or `billing_mode` (default `profile`) |
| `task_scope` | `main_loop` (`task = ''`), `auxiliary` (`task != ''`) or `all` (default) |
| `host` | reporting node filter — see the limitation in §6 |
| `provider` / `model` / `billing_mode` | exact-match filters |
| `include_sessions` | attach the first 10 contributing session ids to each group |
| `order` | `asc` or `desc` (default `asc`) on the group key |
| `limit` / `cursor` | keyset pagination; a cursor is bound to the query fingerprint and the resolved window, so changing a filter mid-pagination is `E_CURSOR_INVALID` rather than a silent page shift |

Payload keys: `period`, `filters`, `measurement`, `totals`, `coverage`, `reconciliation`,
`errors`, `groups`, `pagination`.

Each group (and `totals`) carries:

- `tokens_in`, `tokens_out`, `tokens_cache_read`, `tokens_cache_write`, `tokens_reasoning`,
  `tokens_io` — summed ledger counters at the aggregate layer;
- `api_cost` — `{estimated_usd, actual_usd, cost_status, cost_statuses, sources}` for calls
  that are **billed per token**;
- `allotment` — `{included_calls, included_tokens_io, included_tokens_cache_read,
  included_tokens_cache_write}` for calls that a subscription already paid for;
- `invoice_usd` — always `null` today (see §3);
- `cost_inconsistent_rows`, `warnings`, `why` — the disclosure surface.

## 3. API cost is not allotment

The partition is the point of the tool (§6.6.6):

1. **API cost** is only the `pay_per_token` side: estimated or actual USD for metered calls.
2. **Allotment** is only volume: calls and tokens that rode a subscription. It never contains
   money — not even a zero.
3. A subscription row that still carries a non-zero `estimated_cost_usd` is **not** priced
   into `api_cost` and **not** folded into allotment money. It increments
   `cost_inconsistent_rows` and adds `cost_inconsistent_rows` to `warnings[]`, so the
   estimate is disclosed without corrupting either side.
4. `invoice_usd` is always `null`; when included calls exist, `why.invoice_usd` is
   `NA_COST_INCLUDED_NO_INVOICE`. The field sits next to `allotment`, not inside it, because
   §6.6.6 C1 keeps money out of the allotment block.
5. `actual_usd` stays `null` until a real invoice/charge is recorded; never substitute the
   estimate.
6. `billing_mode_unrecorded_calls` counts rows with no `billing_mode`, with
   `why.billing_mode` = `NA_BILLING_MODE_UNRECORDED`.

Measured vs estimated is stated per group: `cost_status` is `estimated`, `actual`, `mixed`,
`included_only` or `null`, and `warnings[]` names every caveat rather than burying it.

## 4. `fleet_agents` contract

| parameter | meaning |
| --- | --- |
| `node` | fleet node name; defaults to the local node |
| `profile` / `profiles` | mutually exclusive allow-listed scope |
| `since` / `until` | window over **effective activity** (`last_activity_at`, falling back to `started_at`); default is the 30-day code constant `AGENT_DEFAULT_PERIOD`, echoed in `period.label` |
| `state` | `open`, `ended`, `reaped`, `archived`, `unknown` |
| `provider` / `model` / `source` | exact-match filters |
| `include_usage` | join the ledger into a per-agent `usage` block (default `true`) |
| `include_delegation_rows` | emit synthetic rows for delegation-only workers (default `false`; see §5) |
| `order` / `limit` / `cursor` | keyset pagination, same fingerprint rules as `fleet_usage` |

Payload keys: `period`, `filters`, `agents`, `pagination`.

Lifecycle is **durable-only**: `live_state` is always `null` with `NA_NOT_EVALUATED`, and a
session whose end was never recorded reads `lifecycle: unknown` (basis
`durable_proxy`) rather than being guessed open or ended. `agent_id` is
`node|profile|session`, stable across reads. `end_reason` is verbatim (§6.6.3) up to 256
characters; a longer value is cut and flagged with `end_reason_truncated: true` rather than
carrying unbounded text into the payload.

The per-agent `usage` block uses the ledger's own column vocabulary — `input_tokens`,
`output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `reasoning_tokens`,
`usage_rows`, `estimated_cost_usd`, `actual_cost_usd`, `cost_status` — not the aggregate
`tokens_*` names. A session with no ledger rows gets `usage: null` and
`why.usage = NA_USAGE_NOT_COLLECTED`.

## 5. Delegations

`async_delegations` records a worker's `state`, dispatch/delivery timestamps and a
`task_json` blob. The parent session row gets a `delegations` roll-up:
`{count, by_state, delivered, pending, last_dispatched_at, roles[], why}` where `roles` is the
whitelisted `{role, model}` extraction and `why` is `NA_ROLE_UNLINKED` when rows exist — the
table records no child session id, so a delegation can never be linked to an inventory row.

`include_delegation_rows: true` additionally appends synthetic agent rows for those workers:
`agent_id = node|profile|delegation:<delegation_id>`, `session_id: null`,
`why.session_id = NA_DELEGATION_SESSION_UNLINKED`, `source: "delegation"`, capped at
`DELEGATION_ROW_LIMIT = 50` per parent and counted in `pagination.synthetic_rows`. Synthetic
rows are appended after the session page and are counted against the 64 KiB response budget: if
they do not fit they are dropped, `pagination.truncated` is set, and
`pagination.synthetic_rows_omitted` reports how many were cut (they have no session cursor
anchor, so `has_more` is not fabricated for them). The flag is **off by default** because those
rows extend the §6.5 identity space; treat it as owner-gated.

## 6. Limitations and measured reality

- **18-column ledger, no host column.** Live `session_model_usage` tables have 18 columns and
  no `host`. The `host` dimension therefore reports the local node name only; any other value
  matches no rows (a measured zero over that filter, not an error). There is no per-row host
  attribution to invent.
- **Coverage is disclosed, not assumed.** `coverage` reports rows and calls inside the
  effective window versus the ledger total, plus `rows_without_timestamps`. Ledger rows
  without timestamps are counted in totals and reconciliation but never bucketed into `day`.
- **Unmeasurable is `null`, never `0`.** Every `null` names a `why` token; every measured zero
  is `0` with no `why`. `NA_*` codes are the closed vocabulary in DESIGN §6.6.8 (the agent
  group key adds `NA_MODEL_UNRECORDED` for a null model — spec-annotated in DESIGN v0.9
  §6.6.8).
- **`sessions` are the reconciliation anchor.** `reconciliation` compares session counters to
  ledger sums so a silent double-count or a missing ledger shows up as a number, not a hunch.
- **No config keys yet.** `DEFAULT_PERIOD` and `AGENT_DEFAULT_PERIOD` are code constants;
  exposing them in `FleetwatchConfig` is pending owner approval, and no new keys are read.
- **Scope drift is visible.** A profile whose ledger table is missing or lacks a required
  column fails the read with `E_SCHEMA_MISMATCH` / state `unknown` rather than contributing a
  zero; other profiles still answer, and the envelope names the excluded source.

## 7. Envelope states

`ok` (all sources read), `empty` (window/filter selected nothing), `unknown` (the only usable
source was unreadable — e.g. missing ledger table), `unreachable` (scope refused, home
unreadable), `partial` is never claimed: a degraded read that still returns rows uses `ok`
with `code`, `reason` and `excluded_sources` set.
