# Configured providers: `fleet_providers` and `fleet_provider_limits`

Two read-only MCP tools answer "what is this fleet wired to?" and "how much quota is left?".
The first reads local configuration and the usage ledger; the second answers that Hermes
persists no quota at all. Neither opens a socket, and neither touches a credential. Both reply
with the DESIGN §3.2 envelope. This document is the operator-facing contract for DESIGN v0.9
§6.6.4 (providers) and §6.6.7 (limits).

The distinction between them is the point. Provider *presence* is a configuration fact and is
observable; provider *allotment* is a billing fact that no local file records, so it is not.

## 1. Scope and data sources

- `fleet_providers` reads three sections of each permitted profile's `config.yaml` —
  `model:`, `providers:` and `delegation.backends.model_map.options` — and nothing else. A
  top-level section that is not one of those three is skipped without being parsed, so an
  unrelated `gateway: {providers: …}` block can never surface as a provider.
- It joins that view to the usage ledger (`session_model_usage`), which is the only evidence
  that a configured provider was ever actually called. Attribution is per
  `billing_provider`; a ledger row with an empty provider is unattributed and is never
  assigned to a provider by guesswork.
- `fleet_provider_limits` reads the same configuration (for the row set) and **no** ledger:
  the ledger records spend, not allowance, and spend is not quota.
- The scope is an **allowlist**, never a directory scan: with neither `profile` nor `profiles`
  the tools cover `sessions.allow_profiles`; a profile outside that list is refused with
  `E_NOT_FOUND` / state `unreachable` — the same envelope a non-existent profile gets — and the
  refusal never echoes the name it denied. An
  empty allowlist refuses everything.
- Every database is opened `mode=ro`. `config.yaml` is read as text and projected onto a
  fixed field set — it is never executed, never resolved through the environment, and never
  reproduced.
- The rows the tools return are **per profile**. When the allowlist contains the `default`
  profile, its `model:` block is reported once with `scope: "global"` and `profile: null`;
  every other row names its profile.

## 2. `fleet_providers` contract

| parameter | meaning |
| --- | --- |
| `node` | fleet node name; a node that does not name the one local home is refused with a coded envelope |
| `profile` / `profiles` | mutually exclusive scope (max 16), must be allow-listed |
| `include_routes` | include `delegation.backends.model_map.options` rows (`scope: "route"`); default `true` |
| `provider` | exact-match provider name filter |
| `limit` / `cursor` | keyset pagination, default 200, maximum 500; a cursor is bound to the filter fingerprint **and** to the config/ledger revision, so a config edit mid-pagination is `E_CURSOR_INVALID` rather than a silent page shift |

Payload keys: `filters`, `providers`, `pagination`.

Each row has a closed `scope` (`global`, `profile`, `provider_entry`, `route`) and carries:

| field | source | when unknown |
| --- | --- | --- |
| `profile` | allow-listed profile name | `null` for the `global` row |
| `role` | `model_map.options[].name` | `null` outside `route` rows |
| `provider` / `model` / `default_model` | `model.provider`, `model.default`, `providers.<name>.default_model` | `null` |
| `models` | `providers.<name>.models` | `null` |
| `api` | `providers.<name>.api` — the configured adapter hint, not a live probe | `null` |
| `endpoint_host` | `base_url` reduced to `host[:port]` | `null` |
| `endpoint_is_loopback` | whether `endpoint_host` is loopback (`localhost`, `127.0.0.0/8`, `::1`) | `null` |
| `auth_method` | **never read** | always `null` + `NA_AUTH_NOT_OBSERVABLE` |
| `credential_present` | **never read** | always `null` + `NA_CRED_NOT_OBSERVABLE` |
| `observed` | ledger rows for this provider in this profile: `billing_modes`, `models_seen`, `api_calls`, `last_seen` | `null` + `NA_USAGE_NOT_COLLECTED` |
| `pricing` | `cost_source` values and `sessions.pricing_version` seen for this provider | `null` + `NA_COST_UNPRICED` |
| `why` | closed `NA_*` token per unknown field | `{}` entries omitted |

Three consequences worth stating plainly:

- **A configured provider is not a working provider.** `api` is the adapter the config asks
  for; nothing here proves a request succeeded. `observed` is the only evidence of use, and it
  is evidence about the *past*, not a liveness claim (`live_state` does not exist on these
  rows).
- **A credential-looking key is dropped by name.** Any key matching
  `(key|token|secret|password|passwd|credential|auth|bearer|cookie)` is discarded before the
  value is even compared; only the key path is recorded internally and it is not published.
  The tool cannot tell you whether a credential exists, and that is deliberate.
- **`endpoint_host` is a host, never a URL.** Userinfo, path, query and fragment are stripped
  before the value leaves the module, so `https://user:pw@host/v1?x=1` reports `host`.

## 3. `fleet_provider_limits` contract

| parameter | meaning |
| --- | --- |
| `node` | as above |
| `profile` / `profiles` | mutually exclusive scope (max 16), must be allow-listed |
| `provider` | exact-match provider name filter |
| `limit` / `cursor` | keyset pagination, default 200, maximum 500, bound to the config revision |

Payload keys: `filters`, `limits`, `pagination`.

One row per `(profile, provider)` for the providers the configuration names. Every limit
field is `null`:

| field | reason |
| --- | --- |
| `requests_limit`, `requests_remaining`, `requests_reset_at` | `NA_LIMITS_NOT_PERSISTED` |
| `tokens_limit`, `tokens_remaining`, `tokens_reset_at` | `NA_LIMITS_NOT_PERSISTED` |
| `quota_basis`, `source`, `observed_at` | `NA_LIMITS_NOT_PERSISTED` |
| `plan_id`, `plan_renewal_at` | `NA_PLAN_NOT_PERSISTED` |

The envelope is `state: "unknown"` with code `E_LIMITS_NOT_OBSERVABLE` — always, including
when the row list is empty. `unknown` is the honest state: the read succeeded, and what it
established is that no source exists.

## 4. Why limits are not observable

Hermes stores no durable quota, credit or plan record. Concretely, in local state:

- no `state.db` table carries a limit, remaining, reset or plan column;
- the gateway keeps rate-limit state in process memory, so it dies with the process and is not
  queryable from outside it;
- the account-usage cache and the plan allotment used by `plan_limits.py` are derived from a
  live account snapshot, which means they are (a) not persisted and (b) only reachable by
  calling an external API.

DESIGN §6.6.1 lists the source for this tool as "none (no durable source exists)", and the
§6.6.12 open question about shipping it as a declared-unknown stub was answered by shipping
the stub. So this tool returns structure without numbers:

- it never derives a limit from a config entry (`providers.<name>.limit` is not a thing, and a
  model name is not a quota);
- it never calls a quota endpoint — that is an external side effect and is not approved for a
  read-only tool;
- it never reports `0`, `""` or `"unknown"` as a stand-in for a missing measurement. An
  unrecorded field is `null` plus a closed `NA_*` token; a *measured* zero would be `0` with
  no `why` entry, and no such measurement exists here.

If a durable limits source ever lands, this tool gains real values and the `why` entries
disappear field by field; until then, the shape is stable and the emptiness is disclosed.

## 5. Pagination, budget and envelope states

- Pagination is the shared §5.9 keyset: opaque `v=1` cursor, `k=providers` or `k=limits`,
  `p="*"` for the multi-profile case, `a` = last row's composite key, `w=[until, revision]`.
  The revision folds the summed `config.yaml` mtime and the usage-ledger high-water rowid, so
  a config edit or new ledger rows invalidate an old cursor instead of shifting the page.
- The response budget is 64 KiB (`sessions.response_budget_bytes`, floor 4 KiB, ceiling
  256 KiB). Overflow drops whole rows tail-first — down to a single-row floor that is never
  dropped — sets `truncated: true`,
  `has_more: true`, a valid `next_cursor`, and the `E_AGENT_LIMIT_TRUNCATED` code. A truncated
  page never contains a partial row, and the truncation code survives an exclusion note.
  One exception, by design: in `fleet_provider_limits` the envelope code stays
  `E_LIMITS_NOT_OBSERVABLE` — that code *is* the tool's payload, so a budget cut surfaces via
  the pagination flags and an added `response trimmed to N bytes` reason note instead
  (`E_AGENT_LIMIT_TRUNCATED` is registered for `ok` envelopes only).
- States: `ok` (rows), `empty` (a successful read with zero rows — providers only; limits is
  always `unknown`), `unknown` (a bad argument, or the limits stub), `unreachable`
  (`E_FORBIDDEN`). A profile whose `state.db` is missing is an exclusion note
  (`excluded_sources`) on an otherwise `ok` response, not a failure of the read: the config
  facts for that profile are still real.

## 6. Limitations, stated

- **No credential or auth classification.** `auth_method` and `credential_present` are
  permanently `null`. A credential-shaped key's presence is not evidence of a working
  credential, and reading it is out of scope by design (§6.6.8, §7).
- **`observed` is per profile, not per process.** Two profiles sharing one provider each get
  their own ledger view; nothing is summed across profiles, because the question "which
  profile is this key used by" is answered by the allowlist, not by aggregation.
- **No attribution without evidence.** A provider the ledger never saw stays `observed: null`.
  The usage ledger's own unattributed rows are visible in `fleet_usage` (`coverage`), never
  reassigned here.
- **Routes are declared, not exercised.** A `route` row says the model map names that provider
  for that role; it does not say the delegation ever ran.
- **`model_map.options` prose is dropped.** Only `name`, `provider` and `model` survive; a
  description field is not published.
