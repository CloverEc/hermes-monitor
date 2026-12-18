# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

**Test-count record policy.** Every test count below records the suite at one specific
commit, not a live total: each is bound to the commit named beside it and is never
retroactively overwritten with a later, larger figure. When the suite grows, the new total
belongs to the entry that changed it; earlier, still-correct counts stay as recorded.

## [Unreleased]

### Added

- **CI — split core and federation-extras test jobs.** The `test` matrix stays on the
  base `--extra dev` install, asserts `cryptography` is absent, and runs
  `pytest -q -m "not federation"` (deselect, never silent skip). A new `federation`
  job (Ubuntu/macOS × Python 3.11/3.12) installs `--extra dev --extra federation`,
  asserts `import cryptography`, enforces a collection floor of 18 federation tests,
  and requires zero skips/failures via the JUnit report. The `mcp` job keeps
  `--extra dev --extra mcp` and deselects the `federation` marker; `lint` installs
  `--extra federation` so mypy type-checks the cryptography-backed code. The 18
  cryptography-dependent contract tests carry `@pytest.mark.federation` (registered
  in `pyproject.toml`), while the new `tests/test_federation_disabled.py` (3 tests)
  runs in the core job and proves the disabled path (`E_FEDERATION_DISABLED` from
  `federation doctor`, core/MCP/plugin imports unaffected, plugin tree never vendors
  federation or imports `cryptography`). Docs: `docs/federation.md` CI test split.
  Test count: **1361 passed** at this commit on Python 3.11 and 3.12
  (`uv run --extra dev --extra mcp --extra federation pytest -q`).
- **FM-5b — federation node/hub core (synthetic only, M5b).** Added the optional
  `federation` extra (`cryptography>=42`) and `hermes_fleetwatch.federation` implementing
  the frozen M5 contract v1.0 core: canonical JSON + Ed25519 signing, schemas/errors/limits,
  explicit config/clock, SQLite `HubCore` (invites, enrollment, sessions, `hello`
  `protocol_versions:["1.0","1.0"]`, heartbeat/backoff, 64 KiB snapshot/delta bounds,
  `snapshot_ack` `request_full` semantics, bounded degraded-summary fallback with
  `truncation_code:"E_BODY_TOO_LARGE"` when both delta and full snapshot exceed 64 KiB,
  on-demand allowlist/redaction/paging/budgets, consumer summaries, metadata-only audit),
  `NodeClient` (signed heartbeat/snapshot/delta/poll/response; in-process and test-only
  127.0.0.1 loopback transports), and explicit CLI `hermes-fleetwatch federation
  status|demo|doctor`. Federation is NOT vendored into the stdlib-only plugin tree
  (remains 62 files; `scripts/vendor_plugin.py --check` green) and is cleanly disabled
  without `cryptography` with `E_FEDERATION_DISABLED` in `federation doctor` (separate
  from the plugin `/fleet doctor` golden checks). No real connection, services, or real
  keys yet; M5c carries transport, real enrollment/keys, and services. Docs:
  `docs/federation.md`. Test count: **1354 passed** at this commit (1338 prior + 16
  federation contract tests) on Python 3.11 and 3.12; `tests/test_readonly_invariants.py`
  gains narrow `federation/node.py` / `federation/store.py` allowlist entries without
  weakening any assertion.
- **FM-4.1..FM-4.4 — native Hermes plugin (`plugin/`, M4).** FleetWatch now ships as a
  native Hermes Agent plugin: `plugin/plugin.yaml` (manifest_version 2, api_version 1, name
  `hermes-fleetwatch`, kind `standalone`, MIT, `requires_hermes >=0.23.6`, exact
  `provides_tools` for the real 18-tool inventory, dotted `config_schema` generated from
  `fleetwatch-config.schema.json`; no `capabilities`, no `requires_env`) plus
  `plugin/__init__.py`, which inserts the plugin directory once at `sys.path[0]` and imports
  the vendored copy in `plugin/hermes_fleetwatch/` (generated from `src/hermes_fleetwatch`
  by `scripts/vendor_plugin.py`, parity-gated by `--check` and pytest; no `pyproject.toml`
  inside `plugin/`). The plugin import path is SDK-free — it never imports the `mcp` package
  — and `mcp_server/tools.py` needed no refactor. `register(ctx)` does no file, network, SSH
  or thread work; it registers all 18 existing `fleet_*` tools in toolset `fleet` (no
  `override=True`, handlers/schemas/envelopes/paging/redaction/allowlists reused verbatim
  from the shared tools module) with a `check_fn` that hides every tool while `homes` is
  empty; `/fleet [status|doctor]` via `ctx.register_command`; and
  `hermes fleetwatch status|doctor|purge-data` via `ctx.register_cli_command`. Default-deny
  is unchanged and documented: install with `--no-enable`, `homes: []` and
  `sessions.allow_profiles: []`, and unlisted profiles answer `E_NOT_FOUND` (never an empty
  success). One collector runs per install unit via a non-blocking exclusive OS `flock` on
  `plugin_data_dir("hermes-fleetwatch")/collector.lock` held for the process lifetime,
  acquired lazily on first use (never in `register()`): the leader collects and atomically
  writes `snapshot.json`; followers read only that snapshot and degrade to a coded
  `stale`/`unreachable` envelope (`E_PARTIAL_NODE`, never an empty list), including
  missing/corrupt snapshot and unwritable data-dir error paths. `purge-data` refuses while
  the lock is held and deletes only `plugin-data/hermes-fleetwatch/`; plugin-data survives
  a simulated uninstall that removes only the plugin directory. The standalone collector
  boundary is tested with a synthetic `HERMES_HOME` and no Gateway running (core snapshot
  CLI and shared function); M4 adds no service unit, no SSH/network/Tailscale setup and no
  auto-registration. Kanban hooks are omitted in M4 and documented as deferred in
  `docs/plugin.md`. Docs: README native-plugin section, `docs/plugin.md` with the
  compatibility matrix (Hermes 0.23.6 verified-by-source on macOS; Linux real host/CI and
  Contabo v1.0.2 UNVERIFIED, public-diff notes only), and the "Future: standalone Collector
  user service (not in M4)" section. CI gains a `plugin` job for vendor parity, manifest
  checks and fake-ctx/single-collector tests (never installs into a real Hermes profile).
  Target commit: `5889950` (`feat(plugin): add M4 native plugin with vendored core and
  tests`; CI commit `c286e5c` adds no tests). Tests: 1330 passed on both CPython 3.11.18
  and 3.12.16 (`uv run --python 3.11/3.12 --extra dev --extra mcp pytest -q
  -p no:cacheprovider`), including 33 new plugin cases (vendor parity + drift detection,
  manifest/validator, fake-ctx registration/default-deny, subprocess flock duplicate-start,
  follower degraded envelopes and error paths, uninstall survival and purge scope).

- **FM-44 — content continuation retrieval for `fleet_session_messages` (P1).** The
  per-message cap no longer ends a read: `fleet_session_messages` takes four optional
  arguments — `message` (the `messages.id` the listing already reports) plus
  `content_offset`, `content_limit` and `content_token` — and returns that one stored body
  in redacted chunks. Omit them and the response is the unchanged default listing, byte for
  byte, so no existing client or contract moves. Enforced shape: the **whole** stored body
  is redacted before the first slice, so a secret straddling a chunk boundary is masked in
  the string that gets split; offsets are Python `str` code points into the redacted text
  (astral-plane characters count once); the effective chunk cap is
  `min(4000, sessions.max_message_chars)` — 4000 is the hard ceiling, so a request may
  only lower it and raising the config above 4000 does nothing; the payload is
  byte-clamped to `sessions.response_budget_bytes` on a code-point boundary, never by
  dropping the row, and the fully serialized response adds only the bounded envelope
  (well under 1 KiB) on top — far below the 256 KiB hard cap; when the metadata alone
  fills the budget, the answer is `E_CONTENT_BUDGET_TRUNCATED` with an empty chunk and a
  non-null `next_content_offset`: an explicit, labelled zero-progress outcome
  (`E_CONTENT_BUDGET_TRUNCATED`), never a silent one; `content_token` is a 16-hex
  sha256 prefix over the **publishable, fully-redacted** representation — the same
  domain-tagged (`fm44-redacted-v1`) string the chunks are sliced from, never the raw row,
  so a secret-only edit that redaction erases keeps the token while a visible edit or a
  redaction-pattern change moves it — and a mismatch on a later chunk returns
  `E_CONTENT_STALE` so old- and new-revision chunks can never be spliced (restart at
  offset 0; an old raw-basis token is not accepted and mismatches like any other 16-hex
  value). A withheld tool-role body returns
  `E_CONTENT_WITHHELD` with no chunk and no token. Scoping reuses the profile gate and the
  `profile`+`session` join: a nonexistent id, another session's id and another profile's id
  are one `E_NOT_FOUND` shape with no token and no existence signal, and invalid argument
  combinations (`content_offset` without `message`, negative offset, non-positive limit,
  a token that is not exactly 16 lowercase hex characters, `cursor` combined with
  continuation, and `role`/`since`/`until`/`limit`/`max_chars` combined with continuation)
  are rejected as `E_PARSE` before any database is opened. Row paging
  (`has_more`/`next_cursor`) and content paging
  (`has_more_content`/`next_content_offset`) stay separate fields. No new MCP tool: the
  advertised inventory is still 18 and `EXPECTED_TOOLS` is untouched. This is full
  **stored-range** retrieval, not "original Telegram message recovery" — sent-vs-stored
  differences are out of scope (read-only length evidence on the live profile DB: longest
  telegram body 75,086 chars, 488 rows ≥2000, 209 ≥4000, so storage is complete).
  Tests: 1253 passed on both CPython 3.11.18 and 3.12.16 (`uv run --python 3.11/3.12
  --extra dev --extra mcp pytest -q -p no:cacheprovider`), including 47 core
  cases in `tests/test_session_continuation.py` (QA MSG-01..12 plus empty/tail/byte-budget
  boundary/stale-token/publishable-representation-token/invalid-argument invariants) and 3
  wire-level cases in `tests/test_mcp_server.py` (in-memory + stdio + HTTP parity).



- **FM-39 A2 — identity matrix fixtures + Phase A documentation (design §6; stacked on #32).**
  Adds `tests/test_node_key_matrix.py`, a synthetic-home matrix over the identity axes: an
  upgrade (new gateway `code_sha`) churns only the legacy `node_id` version segment while
  `node_key`/`node_key_scope` stay fixed on snapshot/findings/status — and boards/workers,
  which keep their documented Phase A `noversion` tail, are byte-identical across it; a
  clone (same install id, differing hostname) is `ambiguous=true` on all five publishers
  and never merged; two homes with the **same basename** under one install are pinned as
  publishing identical scopes with the `--node` prefix join failing closed (review F4) and
  the limitation is now named in the published `x-identity-schema` annotation, identically
  in all five schema files, with the Phase B intent; two homes with distinct basenames stay
  two scopes, unambiguously; a missing `install_id` is provisional/null on every publisher
  and unreachable by any prefix; a string that is both a board slug and a home basename
  stays two separate axes with no cross-join; and `--node` precedence is pinned as
  configured name → home basename → durable `node_key` prefix. `DESIGN.md` §3.1 and
  `docs/kanban.md` now describe `node_key` as the permanent contract and `node_id` as the
  transitional legacy string. `docs/kanban.md` now states explicitly that `install_id` and
  `node_key` identify Hermes installation units, never physical machines (QA MINOR 2026-12-14).
  No behavior change: `node_id` values, the 18 tool names and
  every `ERROR_STATES` code are untouched, and Phase B remains unauthorized.
- **FM-39 A-core — additive `node_key` identity contract (design §3/§4).** Every
  identity-publishing surface (`fleet_snapshot`'s `value.node`, the per-row `identity` block
  of `fleet_findings`/`fleet_status`, and the `host` block of `fleet_boards`/`fleet_workers`)
  now also publishes `node_key` (the permanent `install_id`, `null` when absent),
  `node_key_scope` (`node_key` + normalized home, so two homes under one install stay two
  scopes), the redaction-safe `home_rel` label, and the attributes `version_segment`,
  `durable`, `provisional` (= `node_key` null) and `ambiguous`. A copied install id seen
  with a differing host attribute is flagged `ambiguous=true` on **every** colliding entry
  and is never merged (mirrors the `E_KANBAN_SCOPE_AMBIGUOUS` fail-closed style);
  provisional identities are excluded from stable `--node` matching, and an unknown or
  multi-home collision at a join site is refused rather than guessed. `--node` keeps the
  existing config-name/home-basename matching and adds a durable `node_key` prefix match.
  An empty or whitespace-only `--node` value matches nothing (legacy unknown-node behavior
  preserved — A-core review F2), and clone ambiguity is pinned on every publisher surface
  including findings rows and worker host blocks (A-core review F1).
  Phase A is non-destructive on the wire: every legacy `node_id` string is byte-identical
  (including the pre-existing `|noversion` tails on boards/workers — Phase B changes those),
  the eighteen tool names are unchanged, and the change is read-side only. Suite: 1233
  passed on CPython 3.11 and 3.12 (`tests/test_node_key_contract.py` adds 12 cases).
- **FM-34a — profile scope is enforced at ingestion across every tool (QA-001, P0).**
  `sessions.allow_profiles` moves from an output filter on a few tools to a read-time gate
  over all seventeen MCP tools, identical over stdio and StreamableHTTP. The collectors build
  one `core.profile_scope.ProfileGate` and apply it before target selection, file open and
  aggregation, so a profile outside the list is **indistinguishable from one that never
  existed** — no name, id, log line, goal, cron job, gateway lock, usage total, count,
  hidden-count, aggregate delta, error code or evidence path. `E_FORBIDDEN` is retired for
  profiles in favour of `E_NOT_FOUND` (denied and missing return a byte-identical envelope;
  board policy, `boards.include`, keeps `E_FORBIDDEN`). Root-level shared logs are filtered
  per record while reading, so totals and occurrence counts describe allowlisted profiles only
  and a line naming an unlisted profile is dropped rather than masked. Board identity columns
  (`assignee`, comment `author`, event `actor`, run `profile`, plus `created_by`,
  `updated_by`, `task_assignee`) collapse to `null` exactly like an unassigned row, with
  `profile_known: false` — no restricted flag, placeholder or count. The legacy
  `profile_activity_hidden` / `profile_activity_note` fields are **removed**: a count of
  withheld profiles is itself an oracle. `config_echo.sessions.allow_profiles` publishes the
  effective allowlist so the gate in force is auditable from the response. An empty allowlist
  denies everything. Host-level liveness and resource readings stay visible but carry no
  hidden-profile detail or counts. Free text is deliberately **not** scanned (owner decision
  pending) — see `docs/config.md`. Round 0 tests: 1148 passed (baseline 1134), adding
  `tests/test_profile_scope_qa001.py`: a 17-tool sentinel scan on the in-process, stdio and
  HTTP transports, denied-versus-missing envelope equality, empty-allowlist deny-all,
  multi-home per-home isolation, aggregate-only-over-allowed, board identity null-collapse
  with positive controls, `config_echo` audit, evidence-path audit, and budget/redaction
  invariants.

  *Review round 1 (independent review, REQUEST CHANGES):*

  - **`fleet_workers` filter is no longer an oracle.** The `profile=` argument was passed
    straight into `read_workers` with no gate, and the board matches `lower(trim(profile))`
    case-insensitively, so `profile='<hidden>'` returned `state=ok`, the hidden claims and
    the echoed `profile_filter` — distinguishable from a name that never existed. The
    filter now resolves only against an allowlisted name; anything else is answered with
    the ordinary empty page (`state=empty`, no claims, `filters.profile` and
    `profile_filter` null, no filter named in the reason), byte-identical to a profile
    that never existed. Allowed names still select their rows.
  - **Root rows are gated by the literal name `default`.** The host-level
    `<home>/state.db` (sessions, goals) and `<home>/cron/` (job ids, `profiles_scanned`,
    `absent`) were read through an ungated `(None, root)` entry, so an empty allowlist
    still leaked the default profile's session ids, cron ids, `<root>` attribution and
    `state_db_bytes`. Those reads — and the findings subjects derived from them
    (`goal:…`, `profile:<root>`) and the resources sizes — now require `"default"` in
    `sessions.allow_profiles`. Denied, they answer an empty page with no rows, no files
    and no attribution, the same answer as a home without those stores; host CPU/memory/
    disk totals, uptime and `gateway.pid` liveness stay visible as a separate scope.
  - **`names_profile` no longer over-collapses.** The bare-substring fallback blanked an
    *allowed* identity whenever a hidden name was a substring of it (hidden `ops` nulled
    allowed `ops-backup`). Identity columns now match on exact name or the anchored
    `profile:NAME` / `profiles/NAME/` shapes only, while the ingestion log filter keeps
    the conservative substring rule on purpose (over-dropping a shared line fails closed).
    The asymmetry is documented in the module docstring and `docs/config.md`. Residual,
    documented rather than implemented: a shared line that names a hidden profile only by
    session id or goal key survives the name-based filter.
  - **Blind spots closed in the suite.** `fleet_workers` and `fleet_tasks` filters are
    covered by a new ten-probe sweep that calls every profile-ish argument with a denied
    and a never-existing name and requires equal answers (clock fields and the caller's own
    literal neutralised); the QA-001 sentinel scan now calls `fleet_workers` with a denied
    profile and forbids the root-level tokens (`qaRoot`, `qa-root-job`, `<root>`) in every
    tool's answer; the empty-allowlist test asserts the snapshot's goal and cron row lists
    are empty (not merely unnamed) and that listing `default` brings them back; and a
    hidden-collapsed task row is required to equal a genuinely unowned row field for field.
    Tests: 1152 passed (matrix without the MCP transport modules: 983), adding
    `test_every_profile_filter_answers_denied_like_never_existing`,
    `test_workers_profile_filter_denies_without_echoing_the_name`,
    `test_hidden_collapsed_identity_matches_a_genuinely_unowned_row` and the
    absent-state-db-equals-hidden-profile case in `tests/test_resources.py`.

  *Review round 2 (independent review, APPROVE with closing items):*

  - **Hidden names collapse in any case (N1).** `names_profile` compared case-sensitively
    while `hides` is case-insensitive, so a hidden `ops` still leaked as the assignee `OPS`
    on an allowlisted board. The exact and anchored (`profile=` / `profiles/…/`) comparisons
    are now casefolded; the `allows()` short-circuit runs first, so an *allowed*
    `ops-backup` / `OPS-BACKUP` still survives. The conservative substring rule in the
    ingestion log filter is unchanged. Unit test:
    `test_names_profile_collapses_hidden_names_case_insensitively`.
  - **Denied profile subtrees are absent from disk buckets, not merely unnamed (N2).**
    The `resources.usage` walk now prunes every `profiles/` directory the gate does not
    allow — including `.deleted` tombstones that discovery omits — so their bytes are absent
    from `buckets.profiles` and `total_bytes` exactly as in a home where they never existed.
    Host sections with no per-profile breakdown (`logs/`, `cache/`, the rest of the home)
    still cover the whole host. Test:
    `test_denied_and_tombstoned_profile_subtrees_are_absent_from_bucket_totals`.
  - **Schema drift removed (N3).** `fleet_status.json` dropped the stale
    `profile_activity_hidden` / `profile_activity_note` `x-payload-keys` entries and rewrites
    the description to the invisibility contract (no hidden-count field exists).
    `test_removed_hidden_count_fields_appear_nowhere_under_schema` scans every
    `schema/*.json` so the field names cannot creep back. Broader idea, not implemented
    here: a generic check that each `x-payload-keys` entry appears in the tool's reference
    payload, or is legitimately conditional.
  - **Docs (N4 / residual 3).** `docs/config.md` now records that host metrics are
    allowlist-scoped where attributable, that `gateway.state.active_agents` is an ungated
    host-level count, and that a `homes:` entry pointing directly at a profile directory is
    equivalent to allowlisting it (a home is a trust root). It also names the accepted
    carve-out from round-2 review: when `default` is denied, its root `state.db`/
    `state.db-wal` bytes still appear inside the filesystem-wide `other_bytes`/`total_bytes`
    disk walk, while the per-file `state_db_bytes` fields are `None`. Tests: 1155 passed
    (matrix without the MCP transport modules: 985).

- **M3.2 — kanban comment bodies are opt-in, budgeted and redacted (FM-32a.3).**
  `core.kanban_ro.list_comments` now returns `body_chars`/`has_body` only by default;
  `include_body=True` (or `kanban.include_comment_body`) adds a redacted body capped at
  `kanban.max_comment_chars`. When bodies are requested a page stops before exceeding
  `kanban.comment_body_budget_bytes`, keeping `has_more`, anchoring `next_cursor` at the
  last delivered row, adding `body_bytes` to `truncated_reason` and setting
  `Page.limit_code=E_KANBAN_LIMIT_TRUNCATED`. Comment pages default to
  `kanban.comment_page_limit` (20). Event payloads are redacted before their existing
  1615-character clip and expose `payload_chars`/`payload_truncated`. The new `kanban`
  config keys are validated (`>= 1`) and documented. No MCP tool surface changes yet.

- **PEM private-key redaction; comment-body budget bounded above (issue #19).**
  `core.redact.redact_text` masks a whole PEM private-key block — `-----BEGIN … PRIVATE
  KEY-----` through the matching END line, any RSA/EC/DSA/ENCRYPTED/OPENSSH/plain label —
  to `[REDACTED:PEM]` before the single-token rules; an unterminated BEGIN masks through
  the end of the string (fail-closed), so truncated evidence cannot leak key material.
  Comment bodies and event payloads are redacted before their character caps, so slicing
  can never expose a fragment. `kanban.comment_body_budget_bytes` is clamped down to 1 MiB
  at load time (schema `maximum` plus docs), and the default-mode `body_chars`/`has_body`
  fields are documented as post-redaction metadata, not body text. Tests: 1035 passed
  (at 2ac4e01), adding all PEM label variants plus unterminated, nested-object and
  idempotence cases, the comment-body cap path, and the budget clamp.

- **M1a — core engine.** A read-only, stdlib-only engine that every surface shares:
  - `core.sqlite_ro` — DESIGN §3.4 tier engine. Prefers a consistent
    `Connection.backup()` snapshot when a live `-shm` proves the DB is open; otherwise
    copies a small DB (`db` + `-wal` + `-shm`) in one traversal (at most one checkpoint
    behind) and never copies a large DB without a lock. `table_has`/`columns_of`
    feature-detect older schemas; `sweep_stale_temp_dirs` clears abandoned copies.
  - `core.config` — validated `Config`/`NodeConfig`/`PollCfg`/`ThresholdsCfg`/`JournalCfg`
    /`HttpCfg`/`RedactionCfg` dataclasses mirroring DESIGN §6.4, `from_mapping()` with
    field-path errors, `to_dict()`, and `load_json_file()`.
  - `core.kanban` — local board enumeration (default + named boards, `current`) and row
    reads for tasks/runs/events/comments, with DESIGN §3.2 envelopes per signal,
    unknown statuses passed through lowercased, and N3/N4 seed fields collected.
  - `core.nodes` — DESIGN §3.1 install identity (`install_id|hostname|version`), with a
    non-durable `unknown` fallback when `install_id` is missing or malformed.
  - `core.redact` — credential scrubbing for token shapes, bearer headers, and
    `password`/`secret`/`token` key-value or JSON pairs, recursively over payloads.
  - `core.snapshot` — `collect_local()` assembly with per-board envelopes, freshness,
    a secret-free `config_echo`, and 0/3/4 exit classification.
- `hermes-fleetwatch snapshot --config PATH | --homes PATH | --home PATH [--out FILE] [--json]`,
  refusing to assume an implicit `HERMES_HOME`.

- **M3a — session history (DESIGN §5.9).** Read-only transcript access, shared by the CLI
  now and the M3b MCP tools later:
  - `core.sessions` — `sessions_list`, `session_messages`, `session_search` and
    `session_relations` over one allow-listed profile's `state.db`, using the §3.4 read-only
    tier (never a write, no full-table scan: keyset pagination on
    `(COALESCE(last_activity_at, started_at), id)` / `id`).
  - Opaque base64url cursors `{v,k,p,s,a,d,f,q,w}` with a `+1` probe row; `has_more` and
    `next_cursor` are anchored at the last delivered row, so concurrent appends cannot
    duplicate or drop entries. Kind, profile, session, direction, filter and query
    mismatches — and cursors whose anchor row vanished — return `E_CURSOR_INVALID` instead of
    repositioning. A relative `--since`/`--until` (`24h`, `7d`, …) is resolved once and its
    window is carried in `w`, so page 2 uses page 1's bounds instead of re-resolving against
    a later wall clock; the fingerprint hashes the requested *spec*, not the resolved epoch.
  - `sessions.allow_profiles` is enforced before any database is opened; a denied or unknown
    profile returns the same `E_FORBIDDEN` envelope with an empty `source` and no existence
    leak. `limit` clamps to `max_limit` (30/100 by default) with `truncated`/`has_more`, a
    `response_budget_bytes` trim keeps `next_cursor` valid, and message text is capped at
    `max_message_chars`.
  - Visibility is fixed in code: `system_prompt`, `model_config`, `origin_json`, `cwd` and
    `git_*` are never selected; tool-role bodies stay withheld unless requested; tool calls
    are summarized to `name`/`id`/capped `args`; every emitted string passes `core.redact`.
    A missing required column (schema drift) yields `insufficient_evidence` naming the
    columns instead of a partial answer.
  - `core.config.SessionsCfg` (§6.4 defaults) and `hermes-fleetwatch sessions
    list|messages|search|relations`, plus the `fleet_sessions`, `fleet_session_messages`,
    `fleet_session_search` and `fleet_session_relations` JSON tool schemas.

- **M1b — collectors.** Collection-only signals (rule evaluation, severity and verdicts stay
  in M2):
  - `core.proc` — the single injectable `run(argv)` / `pid_alive(pid)` seam. Only `ps`,
    `git worktree list --porcelain` and `git -C <repo> rev-parse HEAD` are permitted; the
    only signal use is the probe `os.kill(pid, 0)`. Nothing is ever killed.
  - `core.gateway` (§5.1) — root `gateway.pid`, per-profile `gateway.lock`, heartbeat,
    lifecycle, `gateway_state.json` (nested `{profile: {platform: …}}` and flat keys),
    `gateway_heartbeats` rows, per-pid liveness. Literal `running` is never trusted alone:
    effective state requires row freshness, and consensus needs ≥2 agreeing fresh signals,
    otherwise `unknown`. Topology is `none|single|multiplex|multi-gateway`, with claims kept
    per PID and never merged.
  - `core.logs` (§5.1) — tail-capped (4 MiB) reads of `logs/errors.log` and `gateway.log`
    with timestamp-prefixed multiline attachment, logger allowlist, and
    `(file, first-line sha8)` fingerprints; classifies auth failures (401/403/token/oauth),
    transport errors and rate limits. `auth.json` is never opened.
  - `core.profiles` (§5.2) — tombstone-aware profile enumeration with active-session age,
    log freshness, read-only `state.db` tier probe and cron marker facts. No credential
    judgement.
  - `core.state` (§5.4/§5.5) — `goal:%`/`loop:%` `state_meta` rows from the root DB and
    every profile DB, feature-detected into raw signals (wait barrier, next due, max ticks),
    plus cron `jobs.json`, ticker heartbeat/last-success, `executions.db` status counts and
    lock ages (never acquired). A large DB without `-shm` is `unreachable` per §3.4 and is
    never copied.
  - `core.dispatch_guard` (§5.7, detection only) — claim-without-assign evidence from
    board events/runs, auto-decomposer creations with parent refs, `ps`/`/proc` worker
    scans matched to known boards (redacted command names), and a dependency-free
    `kanban:` block parser for the four dispatch knobs.
  - `core.worktrees` (§5.8, detection only) — workspace listings, `task_workspaces`
    feature detection, and per-workspace git facts via the injected seam, bound through
    `.git` gitfiles. No verdicts and no prune.
  - `schema/` — the ten §6.3 tool JSON Schemas plus `core/envelope.schema.json`.
  - `collect_local()` now emits `gateway`, `profiles`, `goals`, `loops`, `cron`,
    `dispatch_guard`, `worktrees` and `logs` sections for every configured home.
- Tests: 251 total (at dfdad3a), adding gateway consensus/topology, log classification,
  profile inventory, goal/loop/cron signals (including the tier-4 refusal), all four
  dispatch-guard signals via seams, worktree git bindings, schema validity, and
  multi-home assembly.

- **M1d — start-time and optional-artifact fixes (DESIGN v0.3.3).**
  - `core.gateway` (§5.1, F1): recorded `start_time` is normalized to epoch seconds by
    scale (`_normalize_start_time`: seconds, macOS `create_time * 100` centiseconds,
    milliseconds, microseconds); values outside a plausible process-start window — the
    epoch-1975 `< 1e9` sentinel — mean "no record", so the pid check degrades to
    alive-only. The `ps -o lstart=` comparison now allows ±3600 s (locks may fingerprint
    a later boot event than the pid file: 111 s on the live host), and a genuine
    mismatch is `unknown` + `E_PID_REUSED` (new §3.3 code) instead of
    `E_SCHEMA_MISMATCH`. Per-gateway verdicts stay independent.
  - `core.state`, `core.profiles` (§3.2, F2): absent optional artifacts are skippable
    absences. Cron is `empty` when no profile has `jobs.json` and `ok` with
    `value.absent` when some do (never `unreachable` + `E_NOT_FOUND`); a present but
    unparseable `jobs.json` is `unknown` + `E_PARSE`. `profiles.status` lists
    `state.db`-less profiles in `value.absent` instead of implying an unreadable input.
  - Tests: 325 -> 332 (at d37fd18), adding ms/centisecond/sentinel start-time fixtures, the
    ±3600 s boot-drift case, days-drift -> `E_PID_REUSED`, `_normalize_start_time` units, and
    cron-absent profiles with no `unreachable` envelope anywhere.

- **M2a — detection rules (N1–N4) and `findings` CLI.** Rules are pure functions over the
  M1 envelopes: no filesystem reads, no subprocesses, no new mutation surface.
  - `core.rules` — stable-hash `Finding` records (`finding_id`, detector, rule, severity,
    state, node/board/profile, subject, cited evidence paths+values, first/last seen,
    reason) plus `evaluate_findings()` assembly with dedupe by stable id.
  - **N1** `worker_stalled` (claim heartbeat vs `heartbeat_stale_s`, pid probe),
    `claim_expired`, `continuation_hung` (goal wants continuation with no fresh worker).
  - **N2** `goal_stalled` (>900 s), `loop_stalled` (overdue >900 s), `wait_barrier_expired`
    (grace 120 s, error beyond `_MAX_BARRIER_WAIT_S` 1800 s), `ticker_silent` (>200 s).
  - **N3** `unintended_worker` (live board claim on a board with zero legitimately
    claimable tasks), `unauthorized_claim`, `auto_decompose_churn`; reuses the §5.7
    collector output verbatim (macOS env stays `E_PLATFORM_UNSUPPORTED`, never "healthy").
  - **N4** `worktree_orphan`, `worktree_lost`, `worktree_registry_stale`, and
    `worktree_abnormal_cleanup` (reported `insufficient_evidence` until the M2b last-good
    snapshot store exists).
  - **Never fabricate:** any missing, stale or unreachable input yields
    `insufficient_evidence`, and an unreachable board suppresses worker findings instead
    of reporting them healthy (DESIGN §4.1).
  - `core.snapshot` adds the `findings` section; `core.config.ThresholdsCfg` wires the
    §6.4 defaults (claim heartbeat 3600 s, stale claim 14400 s, goal 900 s, ticker 200 s,
    barrier 1800 s, grace 120 s, blocked 24 h) with the existing strict unknown-key
    rejection.
  - `hermes-fleetwatch findings --homes … [--board SLUG] [--json] [--all]` prints firing
    and insufficient verdicts by default, exit `0` (nothing firing), `3` (any firing) or
    `4` (config error).
  - `schema/core/finding.schema.json` publishes the Finding contract; every emitted
    finding is validated and asserted secret-free.
  - Tests: 332 -> 387 (at 1e0715b), adding per-detector firing/healthy/insufficient cases,
    899/901 s and 200/201 s boundaries, stable-id/dedupe, host-unknown suppression, and
    CLI/schema coverage.

- **M2b — resource health (§5.6, Owner mandate 2026-12-09: CPU, memory and disk-free are
  surfaced).** Four envelopes per home, every number either measured or explicitly
  `unknown` — never empty-as-health.
  - `core.resources` (§5.6) — `resources.cpu`: `os.getloadavg()` plus per-pid
    `ps -o pid=,rss=,pcpu=` for the live gateway pids `core.gateway` already resolved
    (the same pid list as `gateway.topology`, never a second scan). `resources.memory`:
    gateway pid-tree RSS from that same `ps` read, plus host totals from `/proc/meminfo`
    (Linux) or the optional read-only `hw.memsize` probe (macOS); an absent probe degrades
    the host-total channel to `unknown` and the envelope still reports RSS (§7 invariant 1).
    `resources.disk`: `os.statvfs()` per home volume (total/free/used bytes, free percent)
    with `value.below_minimum` against the configured minimum. `resources.usage`: a bounded
    `os.walk` du of `profiles/`, `logs/`, `cache/` (`followlinks=False`, FIFOs/sockets
    skipped by mode, unreadable dirs or the ~200k-entry cap ⇒ `ok` + `value.partial` +
    reason), `state.db` + WAL sizes, per-profile log sizes, and a metadata-only
    `skills/.usage.json` summary.
  - `core.proc` (§7 invariant 1) — the argv allowlist grows one read-only probe:
    `sysctl -n hw.memsize` only, guarded by `ALLOWED_SYSCTL_KEYS`. The literal `sysctl` is
    AST-confined to `core/proc.py`; `read_hw_memsize()` returns `None` on any failure so
    callers skip rather than fail.
  - `core.config` (§6.4) — `resources:` block with `disk_free_min_bytes` (5 GiB),
    `min_free_percent` (5 %), `du_cache_ttl_s` (300) and `du_max_entries` (200 000);
    unknown keys and out-of-range values are still rejected with field paths.
  - The du cache is **in-memory for the process lifetime only** — no cache file is ever
    written, preserving the zero-writes claim.
  - Resource findings: §5.6 names no detector id, so a disk below the minimum marks
    `value.below_minimum` (envelope stays `ok`) instead of inventing an N5; resource
    verdicts land in M3 or per DESIGN.
  - `schema/fleet_resources.json` publishes `cpu|memory|disk|usage`; `fleet_status`
    payload keys gain `resources`.
  - Tests: 387 -> 431 (at 7e497bb), adding hermetic `ps`/`hw.memsize`/`/proc/meminfo`/
    `statvfs` doubles, the entry-budget cap, symlink-loop and FIFO safety, unreadable-dir
    `partial`, in-memory cache TTL behaviour, config rejection, and the `sysctl` AST
    confinement.

- **M3b — MCP server (DESIGN §6.2/§6.3).** The same read-only core behind a standard MCP
  surface; the `mcp` SDK (>=1.9,<2) is an optional `[mcp]` extra, never a base dependency.
  - `hermes_fleetwatch.mcp_server` — `hermes-fleetwatch-mcp` and
    `python -m hermes_fleetwatch.mcp_server`. Without the extra the entry point exits `4`
    with an install hint; `import hermes_fleetwatch.mcp_server` and every `core.*`/`plugin`
    import stay SDK-free (CI runs the base matrix without the extra).
  - 7 tools: `fleet_snapshot`, `fleet_findings`, `fleet_status` (existing collectors,
    in-process, no subprocess) and `fleet_sessions`, `fleet_session_messages`,
    `fleet_session_search`, `fleet_session_relations` (the M3a façade).
  - Replies are the §3.2 envelope as JSON text content. Domain outcomes — `E_FORBIDDEN`,
    `E_CURSOR_INVALID`, `insufficient_evidence`, firing verdicts — are results with the code
    visible; `isError` is reserved for internal failures. Every emitted string is re-redacted
    at the boundary (`core.redact`), because snapshot/findings text does not pass through the
    session façade.
  - Transports: stdio by default; StreamableHTTP via `--transport streamable-http` (`--http`),
    `--host`/`--port` (default `127.0.0.1:8765`) and `--auth-env` (default
    `HERMES_FLEETWATCH_TOKEN`). Bearer tokens compare with `hmac.compare_digest`; missing or
    wrong → `401`. A non-loopback bind requires the token plus `--i-know-this-is-public`; an
    unauthenticated listener is only possible on loopback with `--insecure`. `auth.json` is
    never read and no write path is added.
  - `core.config.HttpCfg` gains `enabled` (serve HTTP without a flag) and `auth_env`;
    `--check` prints the resolved transport and the 7 tool names, exit `0`.
  - `schema/fleet_snapshot.json` and `schema/fleet_findings.json` publish the two
    whole-document tools; `fleet_snapshot` always emits one document shape (a single home is
    wrapped in `nodes`).
  - Tests: in-memory transport handshake (`mcp.shared.memory`) with no sockets, schema sync,
    deny-as-result, redaction through the layer, limit-clamp echo, transport selection, the
    HTTP auth matrix, and the base-env exit-4 guard. CI grows an `mcp` job.

- **M3c — review fixes, and the ChatGPT connection guide.** Everything the M2 and M3b
  independent reviews asked for, plus the operator-facing tunnel walkthrough:
  - **Descriptor drift is now structural, not a review habit.** `mcp_server.server` builds each
    tool from `schema/<name>.json` (`tool_document`) and exposes `descriptor_drift` /
    `signature_drift`; the suite asserts both are empty and a mutation test (dropping a
    description, a bound and a property in a copied schema tree) proves the check fires. Eight
    documented parameters that were advertised but not implemented now reach the facade:
    `node` on `fleet_sessions`/`fleet_session_search` (a name that is not this server's home is
    refused, never silently ignored), `include_inactive`/`max_chars` on
    `fleet_session_messages`, `include_inactive`/`max_chars`/`tools` on `fleet_session_search`,
    and `board`/`limit` on `fleet_status` (both echoed in `value.filters`; the out-of-scope
    exception — a requested board outside `boards.include` echoes `filters.board: null` with
    `filters_note: "board_out_of_scope"`, never the denied slug — is the m3s-M1 fix described
    under Fixed below). `fleet_status`
    declares no `since`: it reads the present, so a window would be a lie, and DESIGN §3.2 has
    no code for "your snapshot is too old".
  - **The guide's commands run from any directory.** Every documented invocation now says
    `uv run --directory "$FLEETWATCH_REPO" --extra mcp …`, with `FLEETWATCH_REPO` exported once,
    so a terminal in `$HOME`, a tunnel client and a desktop MCP client that spawns servers from
    its own cwd all work; the parser test runs each documented command from two foreign working
    directories through `bash`, and a path test fails on any `src/`/`tests/`/`docs/`/`schema/`/
    `scripts/` citation that does not exist.
  - **The AST guard follows local copies of a constant.** `MODE = "w"; m = MODE; open(p, m)`
    used to render as unknown — `_scope_env` started from an empty scope — and the guard went
    quiet on a real write. Enclosing constants now seed rendering (and function parameters
    shadow them), pinned by `test_value_flow_guard_follows_local_copies`.
  - **`readOnlyHint` is asserted, not assumed.** An in-memory `tools/list` test checks all
    seven tools advertise `readOnlyHint: true` / `openWorldHint: false` — the annotation ChatGPT
    relies on to treat them as reads.
  - **`--check` reports a refused listener instead of failing on it.** The dry run validates
    configuration and the tool inventory and binds nothing, so a missing bearer token or an
    unacknowledged public bind is printed as `"would_start": false` with the refusal text and
    exit `0`; only starting refuses (`EXIT_CONFIG`). That is also what made the documented
    commands fail on CI while passing on a developer machine: the test inherited a shell that
    exported the token, and `~/.hermes` existed locally but not on the runner. The launcher now
    takes an explicit `environ` mapping and the doc-command test pins `HOME`, the token and the
    documented home paths, so it is the same on every OS.
  - **Every documented command is executed by the test suite.** The parser accepts `--stdio`,
    `--transport {stdio,http,streamable-http}` (with `http` as the §6.2 spelling of
    `streamable-http`) and keeps `--http`; a parametrised test lifts every
    `uv run ... hermes-fleetwatch-mcp` block from `README.md` and `docs/*.md`, joins
    continuations, reproduces the block's exported token, appends `--check` and requires exit
    `0`. A loopback `--insecure` listener still enforces a token that happens to be exported —
    documented, because a tunnel client cannot send a header.
  - **Launcher exit codes split:** `4` is "install the `[mcp]` extra", `5` (`EXIT_CONFIG`) is a
    configuration or listener refusal. README has the table.
  - `serverInfo` reports this package's version (FastMCP passes none down, so `_pin_version`
    sets it on the low-level server), and every tool carries `readOnlyHint=True` /
    `openWorldHint=False`, which ChatGPT needs before it will treat a call as read-only.
    Internal failures re-raise through `guard_internal_errors`, so the `isError` text is redacted
    and length-bounded like every other emitted string.
  - **Docs:** `docs/chatgpt-connect.md` replaces the outline with the live procedure — Secure
    MCP Tunnel (`tunnel-client`, an outbound-only tunnel, *not* Cloudflare), the ChatGPT
    Business/Enterprise/Edu plugin flow, the stdio config for other clients, a verification
    walkthrough with a real `next_cursor` page, a troubleshooting table, and an explicit
    statement that ChatGPT offers only OAuth / none, so the bearer-token listener cannot be
    reached publicly without an OAuth proxy. Response-budget scope and the archived-session
    default are documented in README and at the trim site.
  - M2 review follow-ups carried here: `loop_stalled` fires at exactly `>= 3` ticks, the two
    liveness rules keep their distinct evidence with opt-in suppression
    (`--no-suppressed`, `related_finding`), evidence paths from every rule round-trip through
    `resolve()` (the `join("")` leading-bracket defect is gone), the read-only AST guard
    propagates constants and one level of f-string, and `docs/config.md` +
    `schema/fleetwatch-config.schema.json` document every config section, validated by a
    stdlib-only test.

- **FM-35 — FleetWatch's own identity is a first-class tool (`fleet_info`).** Operators could see
  each node's Hermes gateway version and commit, but nothing could answer "which FleetWatch build
  is running, and from which commit?" without a shell on the host. A new server-scoped read tool
  reports exactly that. It is deliberately **not** merged into the gateway fields: `fleet_status`
  and `fleet_snapshot` describe the *monitored* gateway from `gateway_state.json`, while
  `fleet_info` describes the *observer* process, so a drifted monitor can never be mistaken for a
  drifted gateway.
  - **One new tool, not extra fields elsewhere** (18 advertised tools on the same single registry
    for stdio and StreamableHTTP; the other seventeen contracts are untouched). Profile- and
    board-scoped tools answer under a permission gate where "denied" and "absent" must stay
    indistinguishable; a server-wide identity query belongs outside that surface, so its empty
    argument list, allow-gating and redaction are unchanged and it never widens what the existing
    tools disclose. Published in a new `schema/fleet_info.json`.
  - **What it reports, fail-safe.** `fleetwatch_version` from `importlib.metadata` on the imported
    distribution (falling back to the static attribute, then `null` plus a path-free reason);
    `build_kind` `git` / `wheel` / `frozen` (a `sys._MEIPASS` bundle) / `unknown`; `commit_sha`
    and a `dirty` flag **captured once at import** from the git tree the package actually lives
    in — never re-read, so a `git checkout` after start-up cannot change a running server's
    answer; `started_at_epoch` / `started_at_iso` from the import instant (not the call time),
    always at or before the envelope's `read_at`; and a minimal tool fingerprint (`tool_count`, a
    SHA-256 over the sorted tool names, the envelope schema version) with no schemas. Unobservable
    facts are `null`: a wheel or frozen bundle reports no commit rather than a plausible-but-wrong
    SHA, and detached and unborn checkouts are handled explicitly. The document stays under 2 KB
    and carries no absolute path, user name, profile/board name or credential (asserted in tests).
  - **Read-only plumbing, narrowly widened.** The subprocess allowlist gains exactly one pair,
    `git status --porcelain`, used at import for the dirty flag; `status` without `--porcelain`
    stays refused. No network call, no new dependency, nothing written.
  - **Review round 1 hardening.** Three defects found by the independent review and fixed with
    failing tests written first:
    - *Ambient git environment*: `git` prefers an inherited `GIT_DIR`/`GIT_WORK_TREE` over its
      `-C` argument, so a server started from a hook or build shell could have donated an
      unrelated repository's HEAD. Every allowlisted probe now runs with all `GIT_*` variables
      scrubbed from the child environment (`proc.child_env`); FleetWatch pins its targets with
      `-C` and needs no GIT_* pass-through.
    - *Installed layouts classify from location*: a package copy under `site-packages`/
      `dist-packages` — with matching metadata (`wheel`) or without it (`unknown`, reason
      recorded) — is no longer examined through a repository that merely happens to surround
      the venv; the git probe runs only for trees that genuinely are the checkout.
    - *Version follows the loaded copy*: distribution metadata answers for the first installed
      distribution matching the name, not necessarily the imported copy (`PYTHONPATH` shadows).
      Metadata is trusted only when it describes the loaded package (wheel layout or editable
      root above it); otherwise the loaded module's static `__version__` is reported, with a
      short path-free reason.
    - Documentation count: `docs/chatgpt-connect.md` §1 now says eighteen tools, matching the
      table that already listed `fleet_info`.
  - **Review round 2 hardening.** The version-trust rule itself had a false-negative: PEP 610
    writes `direct_url.json` for *every* direct-origin install (local wheel file, local
    directory, VCS), not only PEP 660 editables, and treating any sidecar as an editable root
    made ordinary installs report `static`/`unknown` with a wrong "different copy" reason.
    Only `dir_info.editable` now switches to the ancestor check — everything else is decided
    by the layout test, with `file:` URLs percent-decoded (`urllib.request.url2pathname`), so
    an editable checkout containing spaces vouches for itself. The 160-character reason budget
    clips at a word boundary instead of mid-word. Covered by direct-unit tests for
    `archive_info`/plain `dir_info`/`vcs_info`/editable-mismatch/percent-escape shapes.
    Round 3 additionally routed the envelope-level `reason` through the same word-boundary
    clip, so it never disagrees with `build_reason`.
  - **Base CI matrix compatibility.** Identity-capture tests are stdlib-only and run in every job.
    The two transport-dependent tests (`stdio/HTTP parity`, `--check` listing) import
    `mcp`/`httpx` lazily behind `pytest.importorskip` and self-skip in the base matrix, which
    installs no optional extra — mirroring the documented Q1b precedent
    (`tests/test_qa_q1b_residuals.py`) rather than adding another workflow-level `--ignore`; the
    dedicated `mcp` job and both full local runs execute them.

- **FM-34b — Q1b residual channels closed (evidence paths, heartbeats, comment stats, shared-log ids).**
  Production QA of the FM-34a gate found four channels that still disclosed a hidden profile
  by identity or by derived value; each is closed here as a tightening only (no new permission,
  no new dependency):
  - **C4 — evidence paths.** Any emitted string carrying a `profiles/<name>/` segment the gate
    denies is rewritten to `profiles/<redacted>/` at the single tool-boundary redactor (so
    findings evidence citing `task_workspaces.workspace_path`, internal error strings and any
    other payload all inherit it), shape preserved and matched casefold. The redactor now also
    covers every session-shaped payload (`fleet_sessions`, `fleet_session_messages`,
    `fleet_session_search`, `fleet_session_relations`), whose builders previously returned the
    `SessionsApi` envelope unredacted, and it recognises a path that ends at a quote, comma,
    sentence period or end-of-string as well as before `/sub` (prefix-safe: `qa-profile-nxyz`
    is not rewritten for `qa-profile-nx`). A heartbeat row whose
    `profile` column is `NULL` but whose `backend_id` names a denied profile is **dropped**, as
    is a legacy flat `gateway_state.json` platform-map entry naming one — neither is emitted as
    `profile: unknown`.
  - **C3 — comment statistics.** A comment whose `author` collapsed to hidden now publishes
    `chars: null`, `has_body: false` and is excluded from both the comment `total` and the page
    `count` (the placeholder row stays only so the cursor does not skip it; `count <= total`
    holds, and the placeholder's `id`/`created_at` and the page's hidden-row count remain
    observable as a documented residual boundary, never the author, text or length).
    `fleet_task_detail` with `include_body` collapses a
    body that names or attributes **only** denied subjects to the exact absent-body shape
    (`body`/`body_chars: 0`, `has_body: false`, no `body_omitted` marker, no reason clause), so
    a hidden-but-existing body is indistinguishable from an absent one; a mixed body that also
    names an allowed profile keeps the ordinary
    explicit `include_body` behaviour plus `redact_text`.
  - **C1 — shared-log id shapes.** New `logs.scrub_shared_ids` (boolean, **default `true`**)
    rewrites bare `t_<8hex>`, `deleg_<8hex>`, `kb_<8hex>`/`task_<8hex>` and
    `YYYYMMDD_HHMMSS_<8hex>` tokens in host-level (unattributed) log samples to
    `<id:scrubbed>`, including the anomaly samples that reach `fleet_snapshot`/`fleet_status`.
    Identifier-boundary matching keeps timestamps, fingerprints, counts and the 64 KiB sample
    budget byte-identical; logs read inside an allowlisted profile keep their tokens, and
    `false` restores the previous samples. This closes the accepted-then-closed shared-attribution
    residual. The on-by-default choice and the final key name deviate from the Rev1 sketch
    (`logs.scrub_id_like`, default OFF): owner ruling 2026-12-13 approved the stricter default
    (ON) and the final key name.
  - **Docs honesty.** `docs/config.md` gains the `logs` section and states plainly that board
    free text is **not** content-scanned (Plan A: `include_body` is the explicit body
    permission; mixed bodies keep it; Plan B stays unimplemented), and that
    `gateway.state.active_agents` / host byte totals are non-attributable but countable deltas
    remain a documented residual (deliberately not clamped). The stale `fleet_status` comment
    (non-allowlisted rows are now skipped entirely, not counted) and the `body_chars` → `chars`
    comment-doc drift are fixed.
  - **Tests.** Synthetic fixtures plant each channel (denied workspace path, NULL-profile
    heartbeat, legacy platform row, hidden-authored comment with a sentinel body, denied-only
    and mixed bodies, shared log line with bare ids); per-channel red→green regressions cover
    casefold variants, denied-vs-absent equivalence, an empty allowlist, cursor stability and the
    65,536-byte comment budget, and a sentinel/canary sweep runs across all 17 tools over
    in-process, HTTP and stdio transports. Reverting any one fix turns at least one test red.
    The denied-vs-absent worker parity test now pins `tools._now()` to one instant for both
    calls (and sleeps through a deliberate second boundary) so the envelopes compare strictly,
    with no excluded fields; positive-control assertions keep `last_claim_age_s` a real
    computed value rather than a blanked one — a regression that let the CI clock tick 140 →
    141 between the two calls is now a red test, not a flake.

- **FM-33c — issue forms that ask for sanitized evidence.** `.github/ISSUE_TEMPLATE/` gains a
  bug report and a feature request, both as GitHub issue forms (`name`/`description`/`labels`
  plus typed `body` fields):
  - **Bug report** collects the FleetWatch version (`hermes-fleetwatch-mcp --version`), the
    Hermes Agent version, OS/Python, and the transport (stdio, StreamableHTTP, or CLI only),
    then repro steps, expected/actual, severity, acceptance criteria, a regression-test note
    and a live-verification note. Its **sanitized evidence** section states the rules — no
    secrets, no raw transcripts, no private board contents, no full paths under the user's
    home, and never a PEM block or `auth.json` value — and a pre-submit checklist repeats
    them.
  - **Feature request** asks for the problem statement, the smallest proposed solution,
    alternatives, acceptance criteria, a security/permission-impact field naming the
    read-only invariants and the `sessions.allow_profiles`/`boards.include` allowlists, and a
    test-and-docs plan.
  - `config.yml` disables blank issues and links the README read-path disclosure, so a report
    cannot skip the form. README gains a "Reporting issues" section.
  - Tests: 0 new tests (documentation only); full suite 1002 passed, including
    `tests/test_mcp_server.py` (at `02d7bdf`).
  - A follow-up polish commit (independent-review fixes) tightens the copy — the `critical`
    severity definition, the `--version` placeholder, the keychain mention in `config.yml`, and
    the redaction-helper pointer — without changing behavior. No test count changes.

- **M3.3 — owner-gated ops update script (`ops/update_fleetwatch.py`, card `t_f2f45e94`).**
  A stdlib-only operator tool that updates an ops checkout, proves the MCP surface, and can
  roll back without touching monitored state. It imports only the stdlib-only redactor from the
  package, so it still plans or recovers when the package itself is broken; no dependency was
  added. Stacked on the FM-32a.3 branch (`a9be1fb`) for the shared issue #19 PEM redaction fix.
  - Modes: `--plan` (default, ordered steps, no side effects, no journal), `--run`,
    `--check-after`, and `--rollback [--sha]`. `--json` makes any mode machine-readable.
  - `--run` order: record the checked-out branch → record `HEAD` → `git status --porcelain`
    clean check (untracked own journal exempt) → `git pull --ff-only` →
    `uv sync --extra mcp --locked` → `--check` plus an `initialize`/`tools/list` stdio probe
    asserting the eleven tool names → tunnel restart step → connectivity check when
    `http.enabled`. A dirty checkout aborts before any pull and is journalled as `aborted`; a
    diverged branch fails the ff-only pull without merging or resetting; a detached HEAD is
    refused up front with a message naming `--rollback` and `git switch`. A failed
    sync/validation/connectivity rolls back and is journalled as `rolled_back` with
    `rollback_sha`.
  - **Rollback re-attaches the branch.** `--rollback` aborts on a dirty tree without touching a
    file, checks out the anchor detached, moves only the local branch pointer with
    `git branch -f <branch> <pre_sha>` (no history rewrite, no `reset --hard`, no push), and
    checks the branch out again so HEAD is attached at `pre_sha`. The checkout is therefore
    immediately re-updatable instead of failing the next `--run` at `git pull --ff-only`. The
    branch comes from the journal's `pre_branch`; a detached HEAD with no recoverable branch
    exits `2` without moving anything. `docs/ops-update.md` documents how to recover a checkout
    that a previous (old-behaviour) rollback left detached.
  - **Restart is print-only.** The step is skipped unless `--restart-service` and
    `FLEETWATCH_OWNER_APPROVED=1` are both present; even then the script only prints
    `launchctl kickstart -k gui/$(id -u)/sh.brew.tunnel-client` and never executes it. The
    tunnel client is shared production infrastructure and its restart stays owner-operated;
    tunnel ID/auth and Claude/ChatGPT connector configuration are not touched, so
    re-registration is not required in principle and clients re-list tools on reconnect.
  - **`--json` purity.** With `--json`, stdout carries exactly one JSON document — the plan,
    the run/rollback journal entry, the check result, or a usage error — and every human line
    (usage banner, restart notice, progress notes, `update result: …`, errors) goes to stderr,
    in all four modes. A parse-time refusal (missing `--config`, `--config` that is not a file,
    `--ops` that is not a directory) now also writes exactly one document to stdout,
    `{"ok": false, "result": "usage_error", "error": {"code": "E_USAGE", "message": …}}`, and
    still exits `2`, instead of leaving stdout empty.
  - Every run appends one JSON line to `ops/update-log.jsonl` (`ts_utc`, `repo`, `pre_sha`,
    `pre_branch`, `post_sha`, `steps[].{name,status,duration_ms,reason?}`, `result`,
    `rollback_sha?`). Output and journal pass through the shared redactor
    `hermes_fleetwatch.core.redact.redact_text` (resolved via a `sys.path` bootstrap next to the
    script; a full local mirror of the same rules — AKIA, JWT, `Basic`, URL userinfo and
    `key=value` credentials included, pinned against the shared redactor by a test — is used if
    the import fails): `$HOME` becomes `~`,
    token shapes become `REDACTED`, and complete PEM private-key blocks (OPENSSH/RSA/EC/
    ENCRYPTED, fail-closed when unterminated) become `[REDACTED:PEM]`. `~/.hermes/auth.json`
    and `.env` files are never opened. The journal is git-ignored.
  - Usage, the owner-approval boundary, journal schema, rollback/re-attach design, `--json`
    contract, exit codes, limits and the ChatGPT/Claude tool re-discovery note are in
    `docs/ops-update.md`, linked from `README.md`.
  - Tests: 1058 total (base-only 960, ignoring `tests/test_mcp_server.py`) (at this commit, up
    from 1055 at `34a2d44`), adding
    `tests/test_ops_update.py` — throwaway git repositories plus fake `uv`/`launchctl` PATH shims
    assert plan order, dirty abort, ff-only pull (including a diverged branch), journal schema
    and redaction, rollback of a failed `--check` and a failed stdio probe, a full
    run→rollback→run cycle with `symbolic-ref`/HEAD assertions after rollback, the dirty-tree
    rollback abort, the detached-HEAD refusal, JSON-only stdout in all four modes, the restart
    double gate (print-only even when approved, `launchctl` never invoked), a raw synthetic
    `OPENSSH PRIVATE KEY` block that must become `[REDACTED:PEM]` with no key-body fragment
    leaking into the journal or the script's output, the absence of `reset --hard`/push/
    force in both the git log and the source, a table-driven check that the PEM-first local
    fallback redactor masks exactly what the shared redactor masks (AKIA, JWT, `Basic`, URL
    userinfo, `key=value` credentials), and the `E_USAGE` document for each of the three
    argparse refusals under `--json` with stderr-only, empty-stdout behaviour without it.

- **FM-32a.4.1 — fleet_boards + fleet_tasks MCP tools (card `t_38127a48`).**
  Two read-only kanban tools, published from the single tool registry so the stdio and the
  HTTP transport advertise byte-identical input schemas (13 tools total).
  `fleet_boards` lists only the boards named by `boards.include` (literal slugs; `boards.exclude`
  is subtracted first) and gives each row the host identity, slug, home/profile attribution,
  counts by status, `last_activity_at` from board-recorded timestamps and its own availability
  state; an unreadable board keeps a coded row (`E_NOT_FOUND` when no database exists,
  `E_UNAVAILABLE` — a new envelope code — when one exists but cannot be read), so a failure is
  never serialised as `boards: []`. `fleet_tasks(board, status?, assignee?, limit?, offset?)`
  pages newest-first with integer `offset`, `has_more` and `next_offset`, defaults to 100 rows,
  clamps a limit above the 500-row `read_board` cap (`limit_clamped`, not an error), redacts
  every title, and stops before exceeding the 65,536-byte page budget
  (`truncated`/`dropped`, code `E_KANBAN_LIMIT_TRUNCATED`) so a page re-anchors at the last
  delivered row. A board outside the allowlist is refused with `E_FORBIDDEN` and one wording
  that never confirms or denies whether the board exists; `kanban.enabled=false` answers
  `E_KANBAN_DISABLED`. Reads use the copy tier only (`prefer="copy"`): the db and its
  `-wal` are copied into a private temp dir and queried there, so no `-shm`/`-wal` is ever
  created in a board directory and the live file is never opened; a live writer's committed
  rows are still visible, at worst one checkpoint behind. An allowlist of boards that all
  exist and are all empty reports `state="ok"` with one `state="empty"` row per board, and an
  excluded board is refused with one policy wording that does not blame `boards.include`.
  A row whose read did not succeed reports `task_count`, `counts_by_status` and
  `last_activity_at` as `null` rather than `0`/`{}`, so "could not look" cannot be mistaken
  for "genuinely empty"; a slug that resolves under more than one home is listed once, under
  the first home in `cfg.homes` order, flagged `duplicate_homes` (while `fleet_tasks`
  continues to refuse the case with `E_KANBAN_SCOPE_AMBIGUOUS`); the published envelope
  `code` enum now lists all 33 `ERROR_CODES` instead of a stale 12 (additive, so
  `schema_version` stays 1); and the byte-budget test walks a >64 KiB board to completion,
  asserting every task arrives exactly once.
  `docs/kanban.md` is new; `README.md` and `docs/chatgpt-connect.md` gained a row each for
  both tools. Tests: 1090 passed (at this commit), adding the first HTTP `tools/list` parity
  check, allowlist/exclude/forbidden/not-found/unavailable/disabled cases, an allowlist whose
  boards all exist and are all empty (a row, not "no board read"), the copy-tier read of a
  WAL-active board with no `-shm` created beside it, offset paging, the limit clamp and the
  byte-budget drop, a full budget-bounded pagination walk with no duplicates or skips, null
  counts for unread rows, a synthetic two-home duplicate fixture, the envelope-enum/`ERROR_CODES`
  pin and the row-schema nullability assertions, plus schema-shape assertions.

- **FM-32a.4.2 — fleet_task_detail + fleet_workers MCP tools (card `t_f291b30b`).**
  Two more read-only kanban tools on the same single registry, so stdio and HTTP advertise
  byte-identical input schemas (15 tools total; `ops/update_fleetwatch.py`'s expected inventory
  moves with them). `fleet_task_detail(board, task_id)` answers one task and refuses to guess:
  the board gate is `fleet_tasks`' gate word for word (`E_FORBIDDEN` for a slug outside
  `boards.include`, never confirming whether it exists; `E_KANBAN_SCOPE_AMBIGUOUS` when the slug
  resolves under two homes; `E_NOT_FOUND` for an allowlisted board with no database;
  `E_UNAVAILABLE` for one that exists but cannot be read), and a `task_id` that is not on a
  readable board is `E_NOT_FOUND` with a task-not-found reason rather than an empty success. The
  row carries the task projection plus `updated_at` derived from the stamps the schema has (the
  live `tasks` table has no `updated_at`), `parents`/`children` read from the many-to-many
  `task_links` edge table (there is no `parent_id` column) with `links_available`, and
  `comment_count`/`event_count` as **numbers only** — comment bodies and event payloads stay out
  of this tool and remain part 3's opt-in surface; a missing comments/events table reports
  `null`, never `0`. The body is an excerpt: `redact_text` first, then clipped to the documented
  `TASK_DETAIL_BODY_CHARS` (2,000) budget with `body_chars` (post-redaction length) and
  `body_truncated`; a PEM block comes out as `[REDACTED...]`; a single row over the 65,536-byte
  document budget withholds the excerpt (`body_omitted`) instead of dropping the answer. The
  `parents`/`children` lists are **capped at `TASK_DETAIL_LINK_LIMIT` (500) ids per direction**,
  with `parents_total`/`children_total`, `*_truncated`/`*_dropped` counts and a document-level
  `links_truncated`, so a synthetic board with thousands of `task_links` rows cannot outgrow the
  guard on the edge table alone; if the capped document still exceeds the guard the excerpt is
  withheld first and then link ids are trimmed tail-first, and the 65,536-byte bound is applied
  to the delivered envelope rather than to `value` alone.
  `fleet_workers(board?, profile?, limit?)` reports **open claims** as the board records them and
  is explicit about what the schema cannot prove. Grounding it on a copy of the live board changed
  the design: the claim/lease data is on `task_runs` (`profile`, `step_key`, `status`,
  `claim_lock`, `claim_expires`, `worker_pid`, `worker_started_at`, `started_at`, `ended_at`,
  `last_heartbeat_at`), while the live `tasks` table leaves `assignee`/`worker_pid`/`claim_lock`
  `NULL` on every row and has no `claimed_at` column at all, and the board's runs carry no
  `ended_at`-open row — so a "worker list" built from `tasks` would have been empty by
  construction. Openness is decided from the columns each board actually has
  (`ended_at IS NULL` where present, else a non-terminal `status`), a board with no `task_runs`
  table says so in `claim_basis` instead of answering zero, and every row carries
  `host`/`home`/`board` identity so claims are never merged across homes (a duplicated slug
  lists one entry per home, unlike `fleet_tasks`/`fleet_task_detail`, which refuse the ambiguity).
  Ages (`claim_age_s`, `heartbeat_age_s`, `claim_stale`, `heartbeat_stale`, `claim_expired`) and
  the document's `staleness` windows stand in for liveness; `liveness` is `claim_open`,
  `liveness_proven` is `false`, and a `liveness_caveat` string states that kanban records claims
  and FleetWatch does not scan processes. A board that was read and has no open claim is
  `state="empty"` with a reason naming the board, its run history, the claim basis and — when a
  `profile` filter was actually applied — the profile the empty list matched; a board
  that could not be read is `state="unreachable"` with its code — the two are never conflated.
  A `task_runs` table with a single timestamp column orders on `COALESCE(col, NULL)` (SQLite
  rejects one-argument `coalesce`, which had turned that old-schema board into an `E_PARSE`).
  Both tools are copy-tier only (`prefer="copy"`), read no auth/env file, and add no dependency.
  The reviewer follow-up on #23 is folded in: `docs/kanban.md`'s "Duplicate homes" section now
  states that when the first resolved home's directory has no `kanban.db` but a later duplicate
  home does, the `fleet_boards` row keeps the first home with `db_present: false`,
  `state="unreachable"`, `code=E_NOT_FOUND` and `null` counts instead of borrowing the later
  copy's database, and a synthetic two-home test asserts exactly that. `README.md` and
  `docs/chatgpt-connect.md` gain a row for each tool, and `docs/kanban.md` gains a section for
  each, including the real `task_runs`/`tasks` column findings. Tests: 1111 passed (at this
  commit), covering the detail gate (forbidden wording identical to `fleet_tasks`, no-database,
  ambiguity), unknown-id `E_NOT_FOUND`, redaction + excerpt budget + PEM masking, counts without
  bodies, a 6,000-edge board whose link lists are capped at 500 per direction with the
  totals/dropped flags set and the document under 65,536 bytes, the over-budget branch that
  withholds the excerpt and then trims ids to the guard, `E_UNAVAILABLE` on an unreadable
  database, workers empty-vs-unreachable, the
  live-shaped `task_runs` fixture with an open and a closed run, the status-only basis of an
  older schema, a board with no `task_runs` table, the exact profile filter plus the empty
  reason naming the profile it matched (and not naming one the board could not apply), and the
  two-home first-home-without-database fixture.

- **FM-32a.4.3 — fleet_task_comments + fleet_task_events MCP tools (card `t_832945dc`).**
  Part 3 of the kanban surface, on the same single registry (17 tools total; stdio and HTTP
  advertise byte-identical schemas and `ops/update_fleetwatch.py`'s expected inventory moves with
  them). `fleet_task_comments(board, task_id, since?, limit?, include_body=false, offset=0)` reads one
  task's comments newest-first (`created_at DESC, id DESC` — `id` breaks a `created_at` tie so a
  backfilled row sorts by when it happened) from the copy tier only, with `fleet_task_detail`'s board gate word
  for word (`E_FORBIDDEN` for a slug outside `boards.include` whether or not it exists,
  `E_KANBAN_SCOPE_AMBIGUOUS` for a slug under two homes, `E_NOT_FOUND` for an allowlisted board
  with no database, `E_UNAVAILABLE` for an unreadable one) and a task id that is not on the board
  as `E_NOT_FOUND` with a task-not-found reason, never an empty success. **Comment bodies are opt-in
  and default OFF**: with `include_body: false` a row carries `id`/`author`/`created_at`/`chars`/
  `has_body` only, where `chars` is the post-redaction length computed in memory; `include_body:
  true` adds a `redact_text`-ed excerpt clipped to `TASK_COMMENT_BODY_CHARS` (2,000) with
  `body_truncated`. The document is held under the same 65,536-byte guard as the other kanban
  tools, withholding **all** bodies first (`body: null`, `body_omitted`, `bodies_withheld`) and then
  trimming the oldest rows, with `count`/`total`/`dropped`/`truncated` and
  `E_KANBAN_LIMIT_TRUNCATED` describing what was withheld. **The full history is paginated**: both
  tools carry `fleet_tasks`' plain-integer continuation contract (`offset` in, `has_more` and
  `next_offset` out; `next_offset` is `null` on the terminal page), the byte guard trims only the
  page and `next_offset` resumes at the first trimmed row, so `dropped` counts what one page could
  not carry and never a silently lost tail — a 1,201-event task pages out 292/293/293/293/30 rows,
  each document at or under 65,536 bytes, until all 1,201 ids have been delivered exactly once.
  **Walks are guaranteed to terminate**: a single row whose delivered JSON alone busts the guard
  can never fit at *any* offset, so instead of a `count: 0` page that repeats its own offset the
  guard skips that one row, reports it (`oversized_skipped` count plus `skipped` `id`/`created_at`,
  and a clipped `type` for events) and advances `next_offset` one past it — the union of delivered
  and skipped ids is the whole history, and a naive `while has_more` walk always ends. A readable
  board whose task has no comments is `state="empty"` with a reason naming the board and task.
  `fleet_task_events(board, task_id?, since?, limit?, offset=0)` returns event rows newest-first
  (`created_at DESC, id DESC`) with `type` (the board's `kind` — the DB column renamed only at the
  wire boundary),
  `actor`, `run_id`, `created_at`, `task_id` and a filtered `payload`: only small allowlisted
  scalar keys are echoed (strings redacted and clipped to 120; `error`/`reason`/`summary` clipped
  to 160 with `payload_truncated`), `actor` is on that allowlist so the key the actor *hint* reads
  first is visible in `payload` too, nested objects/arrays/free-text blobs such as `worker_output`
  are dropped and counted in `payload_omitted`, and a non-object payload is withheld whole rather
  than echoed. Both tools pass `prefer="copy"`, read no auth/env file and add no dependency;
  `README.md`, `docs/chatgpt-connect.md` and `docs/kanban.md` gain a row/section each, including the
  privacy note that bodies are opt-in and OFF by default. Tests: 1134 passed (at this commit),
  covering default-off bodies leaking nothing from a PEM/bearer/`ghp_` fixture, opted-in redaction
  and clipping, the zero-comment empty reason, unknown task/board/policy/unreadable distinctions
  with wording identical to `fleet_task_detail`, the `since` filter and newest-first ordering, the
  body-withholding budget branch under 65,536 bytes, event payload reduction with omission counts,
  full-history pagination walks that reach every row exactly once (1,201-event task in five pages,
  the 517-event issue-#7 shape, 600 comments metadata-only, and a 600-row `include_body=true` walk
  where each page withholds bodies while the metadata keeps paging), a shuffled-`created_at`
  backfill fixture proving `created_at DESC, id DESC` across a two-row-at-a-time walk, the
  `payload.actor` allowlist entry feeding the actor hint, the duplicate-home
  `E_KANBAN_SCOPE_AMBIGUOUS` parity, and a crashed-writer WAL fixture whose
  directory sha256 and file list are unchanged after both reads (tier `copy`, no `-shm`), and
  walks past a single oversized row (a 70 KB comment author and a 70 KB event `kind`): the walk
  still completes, delivered plus skipped ids cover the whole history, the skip is counted and
  named on a `count: 0` page whose `next_offset` advances, and the existing walks are unchanged.

### Fixed

- **FM-4 P1 — single-collector lock shared across all profiles of one Hermes root.**
  The plugin data directory for `collector.lock` and `snapshot.json` is now resolved once per
  Hermes root via `hermes_constants.get_default_hermes_root()` to
  `<root>/plugin-data/hermes-fleetwatch/` (directory mode `0700`, lock file mode `0600`), so
  profiles under `<root>/profiles/<name>` contend for one lock instead of electing duplicate
  leaders. If the helper is unavailable (other Hermes versions), resolution falls back to
  `plugins.plugin_storage.plugin_data_dir("hermes-fleetwatch")` and reports
  `scope=profile-fallback` with a visible `WARN` in `doctor` and `lock_warning` in `status`
  (never silently claiming host-wide scope). `doctor` and `status` now report `lock_scope`
  (`root` or `profile-fallback`) and `lock_path` (path only, no secrets). Lock acquisition
  verifies `os.fstat(fd)` inode/device still matches `os.stat(lock_path)` after `flock`,
  closing and retrying once on mismatch before degrading to an error (never leader on an
  orphaned inode). `purge-data` operates on the shared directory, refuses while any process
  on that Hermes root (any profile) holds the lock, requires the directory name
  `hermes-fleetwatch` under `plugin-data`, refuses symlinked data directories or lock files,
  deletes only that directory, and documents that legacy per-profile directories
  (`<Hermes root>/profiles/<name>/plugin-data/hermes-fleetwatch/` or
  `<custom HERMES_HOME>/plugin-data/hermes-fleetwatch/`) are not touched automatically.
  Docs (`docs/plugin.md`, `README.md`) updated; the existing plugin-data survival test blocks
  `hermes_constants` only to exercise the deterministic profile-fallback path, with no
  weakened assertions. Target commit: `bc53fe4` (`fix(plugin): share collector lock across
  profiles of one Hermes root`; the follow-up docs/changelog commit adds no tests). Tests:
  1338 passed on both CPython 3.11.18 and 3.12.16 (`uv run --python 3.11/3.12 --extra dev
  --extra mcp pytest -q -p no:cacheprovider`), including 8 new cases (shared-root resolver
  with fake and real `hermes_constants`, multi-profile subprocess leader/follower, different
  roots independent leaders, purge refusal from another profile, purge cleanup plus symlink
  refusal, inode-mismatch retry/degrade, and profile-fallback reporting).

### Changed

- **FM-34 — kanban paging contract wording (U-14/U-15, docs only).** `docs/kanban.md`
  now states that the integer `offset` scheme (`has_more`/`next_offset`, `dropped`,
  `oversized_skipped`, terminating walks) is the shipped operational contract for the
  kanban tools that page, and that DESIGN §6.7.4's revision-bound keyset cursor is the
  future target: an additive M4 migration (a `cursor` field beside `offset`, an
  old-offset compatibility window, dual-read) with no breaking change for existing
  clients. `core/kanban_ro.py` marks the keyset helpers (`Page`, the cursor grammar,
  `list_tasks`/`list_events`/`list_comments`) as unwired/M4 target — they have no
  production caller and are kept as the migration candidate. Comments and docs only;
  no behavior change. Tests: 1134 passed (at this commit).

- **FM-31f — `fleet_status` detail rows are scoped to `sessions.allow_profiles`.**
  `profile_activity` and `agents` now answer only for allowlisted profiles: a denied
  profile is counted (`profile_activity_hidden`, implicit `default` included), never
  named, reasoned, or opened, and its `state.db` is never touched. The gateway-level
  profile inventory stays exposed by design (issue #6 contract). The kept page under
  `thresholds.agents_limit` is ranked running > waiting > stalled > unknown > stopped,
  then freshest activity, then deterministic `(profile, session_id)`, and rows report
  `agents_total`/`agents_shown`/`agents_truncated_reason` (`E_AGENT_LIMIT_TRUNCATED`)
  with an `agents_next_action` pointer to `fleet_agents`; the node verdict is computed
  on the pre-clip set, `agents_limit` is validated `>= 1`, and `agents_state` reports
  `unknown` (not `empty`) when default-deny leaves nothing examined. New regression
  tests cover serialized-blob name scanning, denied-DB-never-opened, ranking ties and
  None timestamps, and the hidden-count inventory.
- **FM-31f — one host-health aggregate.** `E_PLATFORM_UNSUPPORTED` on the whitelisted
  OS-channel signals (`dispatch_guard.worker_env`, `resources.cpu`) is now an
  not-applicable reading excluded from `host_state`, the row `state`, and the tool
  envelope `_aggregate` alike, so the three can never disagree; the `resources.cpu`
  per-pid *failure* branch (pids known, counters missing) now reports
  `E_PARTIAL_NODE` so real degradation still votes.
- **FM-31f — `agents_state` reads data, not host health.** A node whose `state.db` is
  readable no longer degrades its agent verdict because an unrelated channel is
  degraded or `install_id` is missing; unreachable homes still report `unreachable`.

- **M3.1c (FM-31c) — findings carry a lifecycle status and an observation window.** Every
  finding from `evaluate_findings` / `fleet_findings` now has `status`
  (`ongoing` | `resolved` | `indeterminate`), `first_observed_ts` and `last_observed_ts`.
  `ongoing` means the condition evaluates true now; `resolved` means it is false now *and*
  every collector signal feeding that rule reports coverage `ok`/`empty`, so the absence is
  trustworthy; `indeterminate` covers an unreachable/unknown/stale section, an errored
  evaluation, or a rule with no declared coverage contract — it is never a silent "clear".
  The window is probed from timestamps the cited evidence already carries
  (`last_heartbeat_at`, `created_at`, `last_turn_at`, the precomputed `*_age_s` fields, …)
  and stays `null` when unsourced: no estimate, and **no new state store** — the monitor
  still writes nothing under `HERMES_HOME`. Resolved rows stay listed (no-evidence-deletion
  rule) and are ordered last so a `limit` cap reaches cleared history first; rows cut by the
  cap stay tallied in `counts` and are flagged by `truncated`, so the cap is never silent.
  Contract table + per-family evidence mapping: `docs/findings-lifecycle.md`; additive
  schema in `schema/core/finding.schema.json`, `schema/fleet_findings.json`.
- **M3.1c finding records are a v2 contract.** `FINDING_SCHEMA_VERSION` and
  `schema/core/finding.schema.json` now say `schema_version: 2`, because `status`,
  `first_observed_ts` and `last_observed_ts` are part of the required finding shape rather
  than optional extras on a v1 record — the number a consumer reads now actually predicts
  the shape it gets. Still pre-0.1, so this is a label correction, not a breaking release;
  the envelope/snapshot `schema_version` (1) is a different contract and is unchanged.
- **Blind spots stay in the default `fleet_findings` view.** A rule that evaluates `ok` over
  partial coverage is `indeterminate`, and hiding it behind `all_findings` made the status
  unusable: without the flag a consumer could not tell "nothing wrong" from "nobody could
  look". Every lifecycle status is now returned by default (ongoing → indeterminate →
  resolved); `all_findings` stays in the response as a compatibility echo.
- **A partial read can no longer report `resolved` (issue #11, lifecycle side).** A collector
  could return `ok` after *excluding* an input: `collect_state` when one `state.db` was
  unreadable, `collect_cron` when a `cron/` directory could not be listed (`Path.is_dir`
  cannot tell "not installed" from "permission denied"). Absence proved on a subset is not
  absence, so those envelopes carry an additive `excluded_sources` count (the state
  vocabulary is unchanged) and `RULE_COVERAGE` evaluation requires it to be zero: the verdict
  stays `ok`, the lifecycle status becomes `indeterminate` instead of `resolved`. Unreadable
  cron directories are no longer reported as `absent`, and a home whose cron dirs are all
  unreadable reports `unreachable` rather than `empty`. Making the *envelopes themselves*
  degrade on a partial read remains open in issue #11.
- README status now reads "M1 complete pending review (core engine + collectors)".
- README documents the MCP quickstart, the `http` config block and the read-only limits, and
  `docs/chatgpt-connect.md` replaces the M3c outline with the tunnel walkthrough.
- **Tests: 794** (696 without the `mcp` extra; at 87d7e46).

### Fixed

- **FM-31f — macOS hosts no longer report `unknown` forever.** A by-design missing OS
  probe channel (e.g. `ps` cannot expose another process' environment on darwin, while
  board-claim probes remain authoritative) previously dragged `host_state`, the row
  `state` and the envelope into `E_PARTIAL_NODE "1 of N signals are unknown"` on an
  otherwise fully healthy node.
- **m3s-M1 — `fleet_status` no longer echoes an out-of-scope board filter.** A requested `board`
  outside `boards.include` now reports `value.filters.board: null` with
  `value.filters_note: "board_out_of_scope"` instead of the denied slug, matching `BoardScope` /
  DESIGN §6.4 R-B4-1 ("never read, counted, or echoed") and the `_safe_config` precedent that
  withholds an out-of-scope `current_board` pointer. In-scope filters still echo unchanged, and an
  absent filter carries no marker.
- **m31a-01 — `fleet_status` node rows now carry the real profile names (#6).** The row builder
  read `value["items"]`, a key no collector writes, while `core.profiles.collect_profiles`
  publishes `{"profiles": envelope}` with the rows at `envelope.value.profiles`; every row
  therefore showed `profiles: []`. The builder now unwraps the published section (wrapped,
  already-unwrapped, or bare `value` dict) and emits `profiles` plus `profiles_state`, so an
  absent directory (`empty`) or an unreadable one (`unreachable`) is never mistaken for a
  verified-empty inventory. `[]` remains the answer for a missing section — no name is invented.

- **M3.1b — `fleet_status` operational layer (DESIGN §6.5).** Every node row now answers
  the four owner questions — is the host reachable, is the gateway alive and which build is
  it, which profiles exist, and what is each agent doing — from evidence the collectors
  already ship. No new probe, no new privileged read, no write path.
  - Additive row keys: `host`, `host_state`, `host_reason`, `gateway_verdict`,
    `profile_activity`, `agents`, `agents_state`, `agents_truncated`. Every pre-existing key
    (including `profiles_state`) keeps its name, meaning and nesting.
  - `agents` holds node + profile + session rows with a five-state verdict
    `running|waiting|stalled|stopped|unknown`, evaluated R0–R4 from observable evidence
    only: an unreadable section or missing clock is `unknown` (never `stopped`);
    `waiting` requires mechanical backing (future `waiting_until`, live `waiting_on_pid`, or
    a free-text `waiting_reason` inside `agent_barrier_grace_s`); `stalled` covers goal idle,
    expired barriers, unbacked waits and loops ≥3 ticks overdue; `stopped` requires positive
    proof nothing should run. The `UNK_NO_RULE` fallback is asserted absent in tests.
  - `last_activity_ts` follows `sessions.effective_activity_at` → `goal.last_turn_at` →
    `loop.last_tick_at` → `null` + `E_LAST_ACTIVITY_UNAVAILABLE`; it is never estimated,
    is RFC3339 UTC on the wire, and `last_activity_age_s` clamps at 0.
  - Machine-readable `E_*` codes on every non-`running` row (`E_WAIT_SCHEDULED`,
    `E_WAIT_ON_PROCESS`, `E_WAIT_GRACE`, `E_WAIT_BARRIER_EXPIRED`, `E_WAIT_UNBACKED`,
    `E_GOAL_IDLE`, `E_LOOP_OVERDUE`, `E_ARCHIVED_SESSION`, `E_WORK_INACTIVE`,
    `E_REASON_STALE`, `E_REASON_UNKNOWN`, `E_REASON_INSUFFICIENT`, …). Unknown version is
    `version: null` + `E_VERSION_UNAVAILABLE`; an ambiguous multi-gateway pid is `null` with
    a code rather than an arbitrary pick.
  - Three operator thresholds under `thresholds.*` — `agent_stop_s` (3600),
    `agent_goal_stall_s` (3600), `agent_barrier_grace_s` (200) — plus the row inclusion and
    cap keys `agent_activity_window_s` (86400, must exceed `agent_stop_s` so a stopped session
    can still be reported) and `agents_limit` (200). All are documented in `docs/config.md`
    and the config JSON schema, and covered by override tests.
  - Regression coverage drives the real pipeline (`tmp` Hermes home → collectors →
    `status_document`), proving intentional wait vs unbacked idle on identical activity,
    unreachable home ⇒ `unknown`, every state reachable, threshold overrides, and reason
    codes on non-running rows.
  - Every agent row now emits `archived` (the value that already drives the R4
    `STOP_ARCHIVED` verdict), so the flag is on the wire instead of being inferred from
    the state — closing the gap where `docs/fleet-status.md` listed the key and
    `_agent_row()` omitted it.
  - **Tests on merged main: 821** (723 base-only: `pytest --ignore=tests/test_mcp_server.py`
    without the optional `mcp` tests) at `f922fa9`, whose tree is identical to the
    CI-tested `ac12dee` (CI run 48422278297, attempt 1, every job green). The 794/696
    figure above stays bound to 87d7e46 by the record policy at the top of this file.

- **M3.4a — `fleet_usage` and `fleet_agents` (DESIGN §6.6).** Two read-only per-profile
  tools; the server advertised nine until the follow-up release grew it to eleven. Both are
  bound to the §5.9 keyset-cursor contract (default 200, cap 500, revision folding the ledger
  high-water rowid), carry the 64 KiB envelope budget that drops whole rows tail-first, and
  register the first runtime use of `E_AGENT_LIMIT_TRUNCATED` (defined in DESIGN §6.5.4 — this
  change is its first registration; the code was not present in `core/__init__.py` before).
  - `core.usage` — `fleet_usage` aggregates one profile's sessions ledger rows
    (`model`, `api_calls`, token and cost fields) over a `today|7d|30d|month|all` period
    (`30d` default, code constants `DEFAULT_PERIOD`/`AGENT_DEFAULT_PERIOD`, ordered `asc`),
    with `unrecorded` cost/model emitted as `null` plus a reason code — never a zero, never an
    estimate. `fleet_agents` answers "what is this profile's agent doing right now":
    verdict rows over the same evidence classes as the `fleet_status` agent rows, scoped by
    `sessions.allow_profiles`.
  - Closure review F1–F10 at `21d0e40`: the `fleet_agents` filter echo passes through
    `_redacted_filters`, so a credential-shaped `provider` argument is never reflected in
    cleartext (HIGH); `NA_DELEGATION_SESSION_UNLINKED` joined `NA_CODES`; `include_delegation_rows`
    is covered for the 50-row per-parent cap and pagination accounting; synthetic rows live
    inside the same byte budget, and rows that do not fit set `pagination.truncated` with
    `synthetic_rows_omitted` rather than a fabricated `has_more`; `end_reason` is clamped to
    256 chars with `end_reason_truncated` instead of storing unbounded user text.
  - `schema/fleet_usage.json` and `schema/fleet_agents.json` (`additionalProperties: false`,
    `x-payload-keys`), contract in `docs/fleet-usage.md`, registered with `readOnlyHint: true`.
  - Tests: 870 total (base-only 772, ignoring `tests/test_mcp_server.py`) (at 21d0e40), adding
    `tests/test_usage.py` — closed-vocabulary `NA_*` invariants, cursor/revision invalidation,
    budget truncation without partial rows, read-only proof (no WAL bytes written), and the
    delegation-row cap accounting.

- **M3.4b — configured providers and the limits that cannot be observed (DESIGN v0.9 §6.6.4,
  §6.6.7, §6.6.8).** Two more read-only tools; the server now advertises eleven.
  - `core.providers` — `fleet_providers` reports, per allow-listed profile, what local
    `config.yaml` says the fleet is wired to: a `global`/`profile` row from `model:`, one
    `provider_entry` row per `providers.<name>` (with `api`, `models`, `default_model`), and
    optional `route` rows from `delegation.backends.model_map.options`. A top-level section
    outside those three is never parsed, so an unrelated `gateway.providers` block cannot
    surface as a provider. `base_url` is reduced to `host[:port]` (userinfo, path and query
    dropped) with a loopback flag.
  - **Credential state is off-limits, by name.** Keys matching
    `(key|token|secret|password|passwd|credential|auth|bearer|cookie)` are dropped before
    their values are compared, and `auth_method`/`credential_present` are always `null` with
    `NA_AUTH_NOT_OBSERVABLE`/`NA_CRED_NOT_OBSERVABLE` — no `auth.json`, `.env`, keychain or
    environment value is ever read.
  - **Evidence, not attribution.** A provider's `observed` block (`api_calls`,
    `billing_modes`, `models_seen`, `last_seen`) comes only from that profile's read-only
    usage ledger; a provider the ledger never saw is `null` + `NA_USAGE_NOT_COLLECTED`, never
    a zeroed counter, and unattributed ledger rows are never reassigned.
  - `fleet_provider_limits` returns one row per `(profile, provider)` whose limit, remaining,
    reset, quota and plan fields are all `null` with `NA_LIMITS_NOT_PERSISTED` /
    `NA_PLAN_NOT_PERSISTED`, because Hermes persists no durable quota source (§6.6.1 lists
    "none"). The envelope is always `unknown` with the new `E_LIMITS_NOT_OBSERVABLE` code: the
    read succeeded and proved the absence of a source. No number is derived from config and no
    external quota API is called.
  - Shared §5.9 keyset pagination (default 200, max 500 for both tools) bound to the filter
    fingerprint and to a revision folding `config.yaml` mtime with the ledger high-water
    rowid, so a config edit mid-pagination is `E_CURSOR_INVALID`; the 64 KiB budget drops
    whole rows and keeps `E_AGENT_LIMIT_TRUNCATED` even when the same page also carries an
    exclusion note.
  - `schema/fleet_providers.json` and `schema/fleet_provider_limits.json`
    (`additionalProperties: false`, `x-payload-keys`), registered with `readOnlyHint: true`,
    contract in `docs/fleet-providers.md`, and the nine→eleven tool count updated in
    `README.md` and `docs/chatgpt-connect.md`.
  - Tests: 923 total (base-only 825, ignoring `tests/test_mcp_server.py`) (at ca1714d), adding
    `tests/test_providers.py` — credential-shaped key/value non-leakage, null-not-zero,
    default-deny refusal without echoing the denied name, endpoint reduction, cursor
    invalidation on config edit, budget truncation without a partial row, and the
    limits-are-declared-unavailable invariants.
  - Follow-up `ac0dbad` (closure review F1–F3) added two `fleet_provider_limits` regressions
    — cursor invalidation on a config edit, and budget truncation that keeps both the
    `E_LIMITS_NOT_OBSERVABLE` envelope code and the pagination flags — taking the branch to
    925 tests (base-only 827) (at ac0dbad).

## [0.0.1] - 2026-12-09

### Added

- Repository bootstrap for `hermes-fleetwatch` (M0): MIT license, README with the
  full read-path disclosure, this changelog, and `pyproject.toml`.
- Standard-library-only package skeleton `hermes_fleetwatch` with the `core`
  envelope helper (`ENVELOPE_STATES`, `ERROR_CODES`, `envelope()`), placeholder
  collector modules, a placeholder MCP entry point, and a zipapp shim.
- `python -m zipapp src/hermes_fleetwatch -m shim:main` single-file build.
- Tests: core import guard (stdlib-only) and smoke/zipapp checks.
- GitHub Actions CI: lint (ruff + mypy), test matrix (Linux/macOS, Python
  3.11/3.12), zipapp build artifact, and a disabled SSH-rehearsal stub.

[Unreleased]: https://github.com/CloverEc/hermes-monitor/compare/v0.0.1...HEAD
[0.0.1]: https://github.com/CloverEc/hermes-monitor/releases/tag/v0.0.1
