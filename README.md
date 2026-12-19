# hermes-fleetwatch

**Read-only, token-free operational monitoring for Hermes Agent across multiple hosts.**

`hermes-fleetwatch` is a multi-host ops monitor for [Hermes Agent](https://github.com/NousResearch/hermes-agent):
it federates independent per-host boards into one cross-host Kanban view, reports gateway and
profile liveness, diagnoses stalled goals and `/loop` tickers, and flags unauthorized
auto-dispatch and worktree damage — without ever writing to Hermes state, sending telemetry, or
touching credentials. One stdlib-only core engine powers two surfaces: a native Hermes plugin
(public Plugin API only) and a standalone MCP server (stdio for local clients, StreamableHTTP
for remote ones such as ChatGPT). Distributed as the Python package `hermes-fleetwatch` in this
repository, `hermes-monitor`.

- **License:** MIT
- **Status:** M3a session history landed (read-only `sessions` CLI group; §5.9 list/messages/search/relations with keyset cursors) and M3b ships the read-only MCP server (`hermes-fleetwatch-mcp`, optional `[mcp]` extra) over the same facade. The ChatGPT/Tunnel walkthrough is M3c.
- **Python:** 3.10+ (base install stdlib only; the MCP server is the optional `[mcp]` extra)
- **Federation (M5b, synthetic only):** manual-start `hermes-fleetwatch federation status|demo|doctor`
  over in-process/test-only loopback transports with the optional `[federation]` (`cryptography`) extra; no real connection, services, or real keys yet — see [docs/federation.md](docs/federation.md).

## What it monitors

| Signal | What it reports |
|---|---|
| Cross-host Kanban | boards, task status counts, runs, events, freshness — per `(node, board)` |
| Gateway & profiles | topology (multiplex vs multi-gateway), liveness consensus, per-profile state |
| Goals & loops | stalled goals (`goal_stalled`), expired wait barriers (`wait_barrier_expired`), un-resumed goals (`goal_resume_failed`), continuations whose session left the active set (`continuation_stalled`), `/loop` tickers, cron `scheduler_alive` (heartbeat + writer pid), `scheduler_firing`, `job_outcomes` (running / late / missed with a reclaim window) |
| Dispatch guard | unauthorized claims, auto-decompose churn (`#auto-decompose:allowed` parent-title exemption), unintended workers, config drift, reclaim storms, `spawn_failed` streaks |
| Worktrees | orphaned, lost, or abnormally cleaned worktrees (needs the in-memory last-good capture of the previous poll); stale worktree registry entries |
| Resources | host load + gateway CPU/RSS (per pid), host memory totals, per-home disk free (bytes + percent), DB/WAL sizes, `profiles/`·`logs/`·`cache/` subtree sizes, per-profile log sizes |

Board visibility is an explicit allowlist (`boards.include` / `boards.exclude`, fnmatch
slug patterns, empty by default): a board that is not named is never opened, counted, or
echoed — not even by name.

Detection and reporting only: nothing is ever reclaimed, retried, paused, killed, or restarted.

## Disclosure: everything this tool reads

Every read is listed here. All paths are host-local and read-only; the monitor keeps its own
state only in its plugin data dir or private temp dirs.

- **Kanban SQLite DBs** — `<HERMES_HOME>/kanban.db`, `kanban/boards/*/kanban.db`,
  `kanban/current`, `board.json`, plus `task_workspaces` rows. Opened through size-aware
  read-only tiers (`mode=ro`, `Connection.backup()` snapshots, or a short-lived copy of small
  DBs); never `hermes kanban`, never migrations, never `.dispatch.lock`.
- **State SQLite DBs** — root `state.db` and `profiles/*/state.db`, read-only, `state_meta`
  goal/loop rows, `gateway_heartbeats`, session activity counts. Same read-only tiers.
- **Hermes config** — the `kanban:` section of `config.yaml` only (effective dispatch
  settings for explainability). No other section, no secret scope.
- **Gateway files** — `gateway.pid`, per-profile `gateway.lock`, `state/gateway.heartbeat`,
  `state/gateway.lifecycle.json`, `gateway_state.json`, `runtime/active_sessions.json`,
  `install_id`.
- **Logs** — `logs/errors.log` and `logs/gateway.log` (read-only, tail-style, redacted),
  cron markers `cron/ticker_heartbeat`, `cron/ticker_last_success`, `cron/jobs.json`,
  `cron/executions.db`.
- **Worker liveness (read-only)** — board claims (`worker_pid`, `claim_lock`) are the
  authority, checked with `os.kill(pid, 0)` existence probes. No signals are ever sent.
  A `ps`/`/proc/<pid>/environ` scan is enrichment only: it can attach a command name to a
  claimed pid, and where the platform cannot read another process' environment (macOS)
  that channel reports `unknown` + `E_PLATFORM_UNSUPPORTED` instead of looking idle.
- **Git** — `git worktree list --porcelain` against repositories that board workspaces point
  at. Never `git worktree prune`, add, or remove.
- **Resource health (§5.6)** — `os.getloadavg()`; per-pid `ps -o pid=,rss=,pcpu=` for the
  gateway pids already resolved from `gateway.pid`/`gateway.lock`; host RAM totals from
  `/proc/meminfo` (Linux) or the optional read-only `hw.memsize` probe on macOS, which is
  skipped when the binary is absent; `os.statvfs()` for each home's volume; a bounded
  `os.walk` of `profiles/`, `logs/` and `cache/` (`followlinks=False`, no FIFO/socket reads,
  ~200k-entry budget). The subtree-size cache and the last-good worktree capture live in
  memory for the process lifetime and are never written to disk; a fresh process therefore
  reports `worktree_abnormal_cleanup` as `insufficient_evidence` until it has seen two polls.
- **Remote hosts** — a content-hash-pinned `fleetwatch.pyz` may be uploaded to
  `~/.cache/fleetwatch/` on allowlisted hosts over SSH and executed there (`python3 <pyz>
  --json`) with a dedicated read-only key. Optional HTTP reads are GET-only against a loopback
  dashboard allowlist.

**Zero writes** to any Hermes path, **zero telemetry** and no egress beyond explicit SSH/HTTP
probes, and **credentials are never read**: `auth.json`, `.env`, `auth.lock`, OAuth tokens and
`gateway-connection-tokens.json` are out of scope by design.

Absence of data is never reported as health. Every value is an envelope carrying `state`
(`ok|stale|unreachable|empty|unknown`), `reason`, and an error `code`, and the pair must be
one the design allows: a non-`ok` state that stands for missing or unreadable input carries a
`code` (`unreachable` + `E_NOT_FOUND` for an absent file, `unknown` + `E_PARSE` for a
malformed one), while `empty` means a read that provably returned zero rows and carries
`code: null`. A channel that could not be read is never summarized as `empty`.

Artifacts the design marks **optional** (per-profile `cron/jobs.json` and `cron/` dirs, a
profile's `state.db`, a profile gateway lock) are not missing inputs: they are reported as
skippable absences — `empty` when no profile has the artifact at all, or `ok` with
`value.absent` naming the profiles that do not — never `unreachable`/`E_NOT_FOUND`.

## Configuration

```yaml
homes:
  - ~/.hermes
boards:
  include: ["hermes-maint"]   # fnmatch slug patterns; empty = no board is surfaced
  exclude: []                 # wins over include
resources:                    # §5.6 collection budgets (not detector thresholds)
  disk_free_min_bytes: 5368709120   # 5 GiB: marks value.below_minimum
  min_free_percent: 5.0             # marks value.below_minimum too
  du_cache_ttl_s: 300               # in-memory only; never written to disk
  du_max_entries: 200000            # walk cap; over it ⇒ ok + partial + reason
```

`--board SLUG` adds a pattern for a single run; `config_echo` in every snapshot reports the
effective scope. The maint deployment lists `hermes-maint` here so its own board is the only
one read.

The excerpt above is the part most people touch. **Every** key — `poll`, `thresholds`,
`journal`, `http`, `redaction`, `sessions` — with its type, default and the rule it feeds
is documented in [docs/config.md](docs/config.md); the machine-readable form is
`schema/fleetwatch-config.schema.json`. Validation is strict: an unknown key or a wrong
type is a configuration error (exit 4), never a silent default.

## CLI

```bash
# one document for every configured home (default findings: firing + insufficient only)
hermes-fleetwatch snapshot --homes ~/.hermes --json
hermes-fleetwatch snapshot --homes ~/.hermes --all        # include ok verdicts (audit)
hermes-fleetwatch snapshot --homes ~/.hermes --out /tmp/snap.json

# rule verdicts only; exit 3 when anything is firing
hermes-fleetwatch findings --homes ~/.hermes --board hermes-maint --json
hermes-fleetwatch findings --homes ~/.hermes --all        # full audit including ok
```

Exit codes: `0` healthy, `3` at least one `firing` verdict (partial), `4` configuration error.
`snapshot --out` refuses a path inside a configured `HERMES_HOME` unless `--force` is given.

Payload keys: a snapshot has `schema_version`, `node`/`home`/`read_at` (single home) or
`homes[]` (multi-home), `config_echo`, the §3.2 envelope sections (`boards`, `goals`, `loops`,
`cron`, `dispatch_guard`, `worktrees`, `profiles`, `logs`, `resources`) and `findings` +
`findings_ok_count`. The `findings` command emits
`{schema_version, read_at, findings[]}`. Each finding record carries `schema_version`,
`finding_id`, `detector`, `rule`, `severity`, `state` (`firing|ok|insufficient_evidence`),
`node`, `board`, `profile`, `subject`, `evidence[]`, `reason`, `first_seen`, `last_seen`.
Every `evidence[].path` is a dot-path that resolves against the same snapshot document
(`boards.<slug>.tasks.value.rows[0]`, `cron.value.cron[0].ticker_heartbeat.age_s`, …); the
test suite walks every fixture finding and fails if a path does not resolve. Thresholds
appear as payload values, never as invented evidence roots.

`findings --json` prints compact JSON; without `--json` the same document is pretty-printed.

## Session history (M3a, read-only)

`core.sessions` (DESIGN §5.9) reads one profile's `state.db` transcript through the same
read-only tier engine as everything else — `mode=ro` + `PRAGMA query_only`, a snapshot or a
short-lived copy when a live writer is present, never a write, never a full-table scan.

```bash
# which profiles may be read at all is config, not a flag:
#   {"sessions": {"allow_profiles": ["maint-lead"], "default_limit": 30, "max_limit": 100}}
hermes-fleetwatch sessions list      --homes ~/.hermes --profile maint-lead [--limit 30] [--cursor C]
hermes-fleetwatch sessions messages  --homes ~/.hermes --profile maint-lead --session SID [--role tool]
hermes-fleetwatch sessions search    --homes ~/.hermes --profile maint-lead --query "flock timeout"
hermes-fleetwatch sessions relations --homes ~/.hermes --profile maint-lead --session SID
```

Each command prints one §3.2 envelope (`state ok|empty|unreachable|unknown`) and exits `0`
when the read succeeded (`ok`/`empty`), `3` otherwise, `4` on configuration errors. A profile
that is not in `sessions.allow_profiles` is answered with `E_NOT_FOUND` and an empty
`source`, byte-identically to a profile that never existed, whether or not its directory
exists — the allowlist is checked before any file is
opened. `sessions.cursor`/`next_cursor` are opaque base64url tokens over a keyset anchor
(`(COALESCE(last_activity_at, started_at), id)` for sessions, `id` for messages and search),
so a page cannot duplicate or drop rows when new messages land between pages; a cursor that
no longer matches its kind, scope, filters or anchor row is rejected with
`E_CURSOR_INVALID` instead of silently repositioning. `limit` is clamped to
`sessions.max_limit` (hard ceiling 100) and the response echoes the effective `limit` with
`truncated`/`has_more`; a per-response byte budget trims the tail of a page and keeps
`next_cursor` pointing at the last delivered row. The budget measures the page payload
(`value.items` plus the cursor fields); the §3.2 envelope wrapper around it is not counted,
which is a deliberate, documented deviation from a literal "whole response" reading — the
envelope is a fixed ~300 bytes of metadata, and counting it would make the page size depend
on how long a `reason` string happened to be.

`--since`/`--until` accept ISO-8601 or a relative span (`24h`, `7d`, `2w`, `3m`). A relative
span is resolved **once**, on the first page, and the resolved window is carried in the
cursor: page 2 still sees page 1's window even if minutes (or hours) passed in between, so a
long pagination never drifts and never trips the cursor fingerprint. Replaying a cursor with a
different `--since`/`--until` spelling is a different request and is rejected with
`E_CURSOR_INVALID` — cursors are opaque, so do not hand-edit them.

Visibility is fixed by the module, not by options: `system_prompt`, `model_config`,
`origin_json`, `cwd` and `git_*` are never selected, tool-role bodies are withheld unless
`--tools results` asks for them, tool calls are reduced to `name`/`id`/capped `args`, message
text is capped at `sessions.max_message_chars`, and every emitted string goes through
`core.redact`. The effective per-chunk cap for **content continuation** is
`min(4000, sessions.max_message_chars)`: 4000 is a hard ceiling, so lowering the config
lowers chunks and raising it above 4000 does nothing. Pass
`message` (plus optional `content_offset`/`content_limit`/`content_token`) to
`fleet_session_messages` and the tool returns that one stored body in redacted,
byte-budgeted chunks — the full stored range, not the original Telegram-sent text. Each
chunk carries a 16-hex `content_token` over the domain-tagged (`fm44-redacted-v1`),
fully-redacted representation: an edit the caller can see, or a redaction-policy change,
makes a later chunk `E_CONTENT_STALE` (restart at offset 0), while a difference redaction
erases does not move the token. Omit those arguments and the listing is unchanged. Messages and search read **active rows only** (the transcript a user would see):
superseded/compacted rows are `active=0` and appear only with `--include-inactive`, which is
the audit view. `messages`/`search` are bounded by a session or a query and never scan the
whole table; only `sessions list` walks its index, keyset-first. `sessions list` hides
archived rows unless `--include-archived` is passed (the same default the MCP tool uses);
nothing hidden is listed, counted or hinted at in the cursors. `relations` reports only what the database records (`parent_session_id`,
`async_delegations`, `resumable_subagents`, `worker_executions`) and never infers a link.
Transcript text is untrusted data: it is quoted, never interpreted as instructions.

## MCP server (M3b, read-only)

`hermes-fleetwatch-mcp` serves the same read-only core to any MCP client (Claude Desktop,
ChatGPT connectors, your own agent) over stdio or StreamableHTTP. It is an **optional
extra** — the base install stays stdlib-only. The commands below run **from the checkout
root** (`uv sync` needs the project); a client that launches the server from its own working
directory needs `uv run --directory /path/to/repo …`, see
[docs/chatgpt-connect.md](docs/chatgpt-connect.md):

```bash
uv sync --extra mcp                 # or: pip install 'hermes-fleetwatch[mcp]'
uv run --extra mcp hermes-fleetwatch-mcp --stdio --homes ~/.hermes
python -m hermes_fleetwatch.mcp_server --stdio --homes ~/.hermes   # same server
```

| tool | what it returns |
| --- | --- |
| `fleet_snapshot` | one fleet document: nodes, gateway, profiles, goals, loops, cron, resources, findings |
| `fleet_findings` | detection verdicts (`firing` / `insufficient_evidence` / `healthy`) |
| `fleet_status` | the compact status summary the CLI prints |
| `fleet_info` | the running FleetWatch process's *own* identity — distribution version, build kind, the commit captured once at import, the import instant, and a minimal tool fingerprint; separate from the gateway version/commit `fleet_status` reports, and never a guessed commit ([contract](docs/config.md#fleet_info-server-self-identification-fm-35)) |
| `fleet_sessions` | paginated session list for one allow-listed profile |
| `fleet_session_messages` | one session's messages (role/date filters, capped bodies) |
| `fleet_session_search` | keyword search inside one session or one profile |
| `fleet_session_relations` | the delegation/parent links the database actually records |
| `fleet_usage` | token/cost aggregates over the usage ledger, grouped and paginated |
| `fleet_agents` | agent inventory from durable session columns, with usage and delegation roll-ups |
| `fleet_providers` | configured providers and role routes for allow-listed profiles, from local config only |
| `fleet_provider_limits` | declared-unavailable limit surface: rows carry `null` plus a closed `NA_*` reason |
| `fleet_boards` | the boards named in `boards.include`: host identity, task counts by status, last activity — a board that cannot be read keeps a coded row ([contract](docs/kanban.md)) |
| `fleet_tasks` | one allowed board's task rows, offset-paged (default 100, hard cap 500), redacted titles, bounded by a response byte budget ([contract](docs/kanban.md)) |
| `fleet_task_detail` | one task by id: redacted body excerpt, parent/child links, comment and event **counts** only — an unknown id is `E_NOT_FOUND`, not an empty success ([contract](docs/kanban.md)) |
| `fleet_task_comments` | one task's comments, newest first, **bodies off by default** (metadata only); opted-in excerpts are redacted and capped, the document is bounded by the 65,536-byte guard, and the full history is paginated with `has_more`/`next_offset` ([contract](docs/kanban.md)) |
| `fleet_task_events` | one board's (or one task's) events, newest first, payloads reduced to allowlisted scalars — the raw payload blob is never returned; the full history is paginated with `has_more`/`next_offset` ([contract](docs/kanban.md)) |
| `fleet_workers` | open task claims per board from `task_runs`, each row tagged with host/home/board and claim/heartbeat ages — a liveness caveat, never a "worker alive" verdict ([contract](docs/kanban.md)) |

`fleet_findings` separates live problems from cleared ones: every finding carries `status`
(`ongoing` / `resolved` / `indeterminate`) plus a `first_observed_ts` / `last_observed_ts`
window taken from the evidence it already cites — see
[`docs/findings-lifecycle.md`](docs/findings-lifecycle.md) for the contract. All three statuses
are returned by default, including the blind-spot case (`ok` computed over partial coverage).

Every reply is one DESIGN §3.2 envelope serialized as JSON text content. A domain outcome —
`E_FORBIDDEN`, `E_CURSOR_INVALID`, `insufficient_evidence`, a `firing` verdict — comes back
as a **result** with the code visible; MCP `isError` is reserved for a genuine internal
failure, so a client never mistakes "the fleet is unhealthy" for "the tool broke".

```jsonc
// config: HTTP is opt-in, loopback by default
{
  "homes": ["~/.hermes"],
  "sessions": { "allow_profiles": ["maint-lead"], "default_limit": 30, "max_limit": 100 },
  "http": { "enabled": false, "host": "127.0.0.1", "port": 8765,
            "auth_env": "HERMES_FLEETWATCH_TOKEN" }
}
```

```bash
# StreamableHTTP, bearer-token gated (401 on missing/wrong token)
export HERMES_FLEETWATCH_TOKEN="$(openssl rand -hex 32)"
uv run --extra mcp hermes-fleetwatch-mcp --transport streamable-http --port 8765 --homes ~/.hermes
# DESIGN §6.2 spells it "--transport http"; both spellings are accepted, and --http is an alias
uv run --extra mcp hermes-fleetwatch-mcp --transport http --port 8765 --homes ~/.hermes
```

Limits and guarantees:

- stdio needs no token; the HTTP listener refuses to start without one unless it binds
  loopback **and** `--insecure` is passed (local development only). A non-loopback bind needs
  the token plus the explicit `--i-know-this-is-public` acknowledgement.
- Same read-only tier as the CLI: `mode=ro` + `PRAGMA query_only`, a snapshot/copy when a
  writer is live, never a write. `auth.json` is never read.
- **Every tool** is subject to `sessions.allow_profiles` exactly like the CLI: a profile
  outside the list returns `E_NOT_FOUND` with an empty `source`, identical to a profile that
  does not exist. See the profile-scope contract in [docs/config.md](docs/config.md).
- Tool output is re-redacted at the boundary (snapshot and findings text never passes through
  the session façade), message bodies are capped, and transcript text is quoted as untrusted
  data — it is never interpreted as instructions.
- `--check` prints the resolved transport, tool inventory and listener plan, then exits without
  serving or binding. A listener that starting would refuse is reported there as
  `"would_start": false` with the refusal text — the dry run tells you, the start refuses.

Exit codes, so a wrapper script can tell the two launcher failures apart:

| code | meaning |
| --- | --- |
| `0` | served, or `--check` succeeded |
| `2` | usage error (unknown flag, conflicting `--stdio`/`--http`, bad choice) |
| `4` | the optional `[mcp]` extra is not installed |
| `5` | configuration error, or a listener start refused for policy (missing token, unacknowledged public bind) |

The ChatGPT/connector walkthrough — Secure MCP Tunnel, the auth options ChatGPT actually
offers, and a paging example — is in [`docs/chatgpt-connect.md`](docs/chatgpt-connect.md).
Token/cost aggregation and the agent inventory are specified in
[`docs/fleet-usage.md`](docs/fleet-usage.md); the configured-provider inventory and why
provider limits cannot be observed are in
[`docs/fleet-providers.md`](docs/fleet-providers.md).
The M5 Hub/Tailscale federation design (proposal only, not implemented or approved) is in
[`docs/design/m5-hub-federation.md`](docs/design/m5-hub-federation.md).

## Ops update (M3.3)

`ops/update_fleetwatch.py` updates a checkout safely and proves the MCP surface afterwards:
plan the ordered steps, fast-forward pull, locked sync, validate `--check` plus a stdio
`initialize`/`tools/list` probe, then append one secret-free line to `ops/update-log.jsonl`.
It is standard-library-only and never restarts a service.

```bash
uv run python ops/update_fleetwatch.py --plan          # default; no side effects
uv run python ops/update_fleetwatch.py --run --config ~/.config/hermes-fleetwatch/config.json
```

A dirty checkout aborts before any pull. A failed sync/validation rolls back to the recorded
pre-update commit. The tunnel restart is double-gated (`--restart-service` **and**
`FLEETWATCH_OWNER_APPROVED=1`) and even then only prints the `launchctl kickstart` command —
it is never executed by the script, because the tunnel client is shared production
infrastructure. Tunnel ID/auth and Claude/ChatGPT connector configuration are untouched, so
re-registration is not required in principle; clients pick up new tools on their next
`tools/list` (reconnect the connector or restart a stdio client). Usage, journal schema,
exit codes and rollback are documented in [`docs/ops-update.md`](docs/ops-update.md).

## Native plugin (M4)

The native plugin is the shortest way to use FleetWatch inside Hermes Agent: it reuses the
same stdlib-only core, tools, envelopes, paging, redaction and allowlists as the CLI and
standalone MCP server. **The plugin itself has no dependencies beyond the Python standard
library** (the `mcp` extra is only for the standalone MCP server). Nothing is installed as a
service, no SSH/network/Tailscale setup is performed, and tools are hidden until you
configure at least one home.

```bash
# 1. install disabled (default-deny procedure)
hermes plugins install CloverEc/hermes-monitor#plugin --no-enable

# 2. enable when ready
hermes plugins enable hermes-fleetwatch

# 3. configure via Hermes config (or `hermes plugins config hermes-fleetwatch`)
hermes config edit
# plugins:
#   entries:
#     hermes-fleetwatch:
#       settings:
#         homes: ["~/.hermes"]
#         boards: {include: ["hermes-maint"]}
#         sessions: {allow_profiles: ["maint-lead"]}

# 4. verify (CLI and in-chat slash command)
hermes fleetwatch doctor
hermes fleetwatch status --json
# in Hermes: /fleet          (status)     /fleet doctor
```

Enable/disable/remove do not touch FleetWatch's data dir:

```bash
hermes plugins disable hermes-fleetwatch   # stop exposing toolset; data remains
hermes plugins remove hermes-fleetwatch    # uninstall plugin; plugin-data remains
hermes fleetwatch purge-data               # deletes only plugin-data/hermes-fleetwatch
```

Defaults are deliberately closed: `homes: []` and `sessions.allow_profiles: []`. With no
homes, every `fleet_*` tool's `check_fn` hides it, and `/fleet`/`hermes fleetwatch doctor`
report the missing configuration instead of reading anything. Add profiles to
`sessions.allow_profiles` explicitly before session tools can return rows (unlisted profiles
answer `E_NOT_FOUND`, never an empty success). The full settings surface is documented in
[docs/plugin.md](docs/plugin.md); all other keys are in [docs/config.md](docs/config.md).

One collector runs per install unit (one Hermes root, shared across all profiles under that
root): the first process to use the plugin takes an exclusive non-blocking OS `flock` on
`<Hermes root>/plugin-data/hermes-fleetwatch/collector.lock` and keeps it for its lifetime.
Other processes, including processes in other profiles of the same root, are followers: they
read only the leader's last `snapshot.json` and return a degraded envelope (`state: stale`
with `E_PARTIAL_NODE` and `staleness_s`, or `unreachable` when no snapshot exists yet) —
never an empty list for unavailable data. `doctor` and `status` report `lock_scope` and
`lock_path`; older Hermes versions without `hermes_constants.get_default_hermes_root`
fall back to the per-profile `plugin_data_dir()` and report `scope=profile-fallback` with a
visible warning. Registration itself does no file, network, SSH or thread work; the lock and
data directory are acquired lazily on first tool use or CLI invocation.

The plugin exposes the 18 existing `fleet_*` tools (toolset `fleet`, no `override=True`),
the `/fleet [status|doctor]` slash command, and `hermes fleetwatch status|doctor|purge-data`.
Kanban hooks are omitted in M4 and documented as deferred; see [docs/plugin.md](docs/plugin.md)
for the hook design notes and the standalone collector boundary. The core snapshot entry
point itself is callable with no Gateway running (`hermes-fleetwatch snapshot --homes … --json`
or the Python function); M4 adds no service unit, and a future optional standalone Collector
user service is described there as out of scope.

## Development

```bash
uv sync --extra dev          # create .venv with dev tooling (pytest, mypy, ruff)
uv run ruff check .
uv run mypy src/hermes_fleetwatch
uv run pytest -q
uv run python scripts/build_pyz.py /tmp/fleetwatch.pyz
python3 /tmp/fleetwatch.pyz --json
```

`scripts/build_pyz.py` stages the package without `__main__.py` (the console entry) and
builds the archive with entry point `shim:main`; `zipapp -m` cannot be combined with a
source tree that already has `__main__.py`.

The core package must stay stdlib-only; `tests/test_import_guard.py` fails the build if any
third-party or `hermes*` import appears under `src/hermes_fleetwatch/core/`.

## Reporting issues

Bugs and feature requests go through the issue forms in
[`.github/ISSUE_TEMPLATE`](.github/ISSUE_TEMPLATE). Blank issues are disabled on purpose:
both forms ask for **sanitized** evidence, because FleetWatch is pointed at a live install.
No tokens or `auth.json`/PEM contents, no raw session transcripts, no private board
contents, and no full paths under your home directory — a real snapshot should be cut down
to the one offending envelope, not pasted whole.

## License

MIT — see [LICENSE](LICENSE).
