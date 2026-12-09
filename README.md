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
- **Status:** M2c review-fix in progress (N1–N4 detection rules + `findings` CLI; §5.6 CPU/memory/disk-free/usage resource health; §5.5 cron, §5.7 dispatch, §5.8 worktrees)
- **Python:** 3.10+ (stdlib only; no runtime dependencies)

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

## Quickstart — MCP server (arrives in M3)

Not yet available. M3 ships `hermes-fleetwatch-mcp` with stdio and StreamableHTTP transports;
the configuration keys and tool list are already fixed by the design document.

## Quickstart — native plugin (arrives in M4)

Not yet available. M4 ships the `hermes-fleetwatch` plugin (`plugin.yaml` + `register(ctx)`)
usable via `/fleet` and the `fleet_*` tools. Until then, only the package skeleton exists.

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

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Hiroyuki Watase / CloverEc.
