# Native Hermes plugin (M4)

`hermes-fleetwatch` ships as a native Hermes Agent plugin in the `plugin/` subdirectory of
this repository. It exposes the same read-only monitor as the standalone CLI and MCP server
through the public Hermes Plugin API (`register(ctx)`), using the vendored copy of
`src/hermes_fleetwatch`.

- **Dependencies:** none beyond the Python standard library. The plugin never imports the
  `mcp` SDK (only `mcp_server/server.py` does, and that file is not on the plugin path);
  `[mcp]` is needed only for the standalone MCP server.
- **No side effects at registration:** `register(ctx)` only wires tool schemas/handlers and
  command registrations. It does no filesystem, network, SSH or thread work. The collector
  lock, data directory and snapshot cache are acquired lazily on the first tool call, slash
  command or CLI invocation.
- **Read-only by construction:** no writes to Hermes state, no SSH/network, no Tailscale,
  no service installation and no auto-registration. The only persistent files are the
  plugin's own cache/lock under `<Hermes root>/plugin-data/hermes-fleetwatch/` (shared by
  every profile of that Hermes root; see "Single collector per install unit").

## Install, enable, configure, verify

The repository root contains the plugin directory at `plugin/`; Hermes installs that
subdirectory from the repository reference `#plugin`.

```bash
# 1. Shortest install; installs disabled (default-deny procedure).
hermes plugins install CloverEc/hermes-monitor#plugin --no-enable

# 2. Enable.
hermes plugins enable hermes-fleetwatch

# 3. Configure through Hermes config (schema-driven editor also works:
#    `hermes plugins config hermes-fleetwatch`).
hermes config edit
```

Settings live under `plugins.entries.hermes-fleetwatch.settings` in `config.yaml`:

```yaml
plugins:
  entries:
    hermes-fleetwatch:
      settings:
        homes: ["~/.hermes"]          # default: [] (default-deny; tools hidden)
        boards:
          include: ["hermes-maint"]
        sessions:
          allow_profiles: ["maint-lead"]   # default: [] (no profile readable)
```

The plugin accepts both nested YAML maps and flat dotted keys (`"sessions.allow_profiles"`)
in its settings. `plugin/plugin.yaml` publishes the `config_schema` generated from the core
config schema; defaults not set in Hermes fall back to the core `Config` defaults
(`DESIGN §6.4`). Invalid values are reported by `fleet_status`/`fleetwatch doctor` as a
coded configuration error, never silently replaced.

```bash
# 4. Verify.
hermes fleetwatch doctor          # config, collector lock (scope + path), data dir, snapshot
hermes fleetwatch status --json   # the fleet_status envelope (+ lock_scope / lock_path)
# in an interactive Hermes session:
/fleet
/fleet doctor
```

`hermes fleetwatch doctor` exits `0` when all checks pass, `4` when configuration or a
required check fails. `hermes fleetwatch status` exits `0` for `ok`/`stale`/`empty`/`unknown`
normal reads, `3` for an `unreachable` envelope (including a follower with no snapshot), and
`4` for a configuration error. Both doctor and status report `lock_scope` (`root` or
`profile-fallback`) and `lock_path` (path only, no secrets); a `profile-fallback` doctor
check is prefixed with a visible `WARN` and the status document carries `lock_warning`.

```bash
# 5. Disable, remove, purge.
hermes plugins disable hermes-fleetwatch   # tools/commands off; data untouched
hermes plugins remove hermes-fleetwatch    # uninstall plugin; plugin-data untouched
hermes fleetwatch purge-data --yes         # delete only plugin-data/hermes-fleetwatch
```

`purge-data` refuses while the collector lock is held (stop any Hermes process using that
Hermes root first, including one running another profile) and removes only
`<Hermes root>/plugin-data/hermes-fleetwatch/`. It refuses a symlinked data directory or
symlinked `collector.lock`, requires the target's directory name to be `hermes-fleetwatch`
and its parent's name to be `plugin-data`, and deletes only that directory. A simulated
uninstall that removes only `<HERMES_HOME>/plugins/hermes-fleetwatch/` leaves the snapshot
and other plugin-data directories intact.

Legacy per-profile data directories from earlier builds, for example
`<Hermes root>/profiles/<name>/plugin-data/hermes-fleetwatch/` (or
`<custom HERMES_HOME>/plugin-data/hermes-fleetwatch/` for a custom profile home), are
**not** touched automatically by `purge-data` or by the current plugin. The plugin now uses
only the shared `<Hermes root>/plugin-data/hermes-fleetwatch/`; remove a legacy directory
manually after confirming no old process still uses it.

## What is registered

`plugin/__init__.py` registers the real inventory: **18 tools** (matching
`hermes_fleetwatch.mcp_server.tools.TOOL_NAMES` and the published `schema/fleet_*.json`
descriptors), all in toolset `fleet`, with no `override=True`:

`fleet_snapshot`, `fleet_findings`, `fleet_status`, `fleet_sessions`,
`fleet_session_messages`, `fleet_session_search`, `fleet_session_relations`, `fleet_usage`,
`fleet_agents`, `fleet_providers`, `fleet_provider_limits`, `fleet_boards`, `fleet_tasks`,
`fleet_task_detail`, `fleet_task_comments`, `fleet_task_events`, `fleet_workers`,
`fleet_info`.

There is no second implementation in the plugin: each handler calls the existing
`mcp_server.tools.*_document` function with the existing envelope, paging, redaction,
board allowlist and `sessions.allow_profiles` checks. `check_fn` returns false while
`homes` is empty or missing, so Hermes hides every tool until a home is configured.

Commands:

- Slash command `/fleet [status|doctor]` (default `status`; `/fleet help` prints usage).
- CLI command `hermes fleetwatch status [--json]`, `hermes fleetwatch doctor [--json]`,
  `hermes fleetwatch purge-data [--yes]`.

## Default-deny and the profile gate

- `homes` defaults to `[]`; `sessions.allow_profiles` defaults to `[]`. With no homes the
  tool `check_fn` hides all 18 tools and direct invocation returns `unknown` /
  `E_SCHEMA_MISMATCH` explaining that homes is not configured.
- The documented install path uses `--no-enable`; enabling is an explicit second command.
- Session tools remain gated by `sessions.allow_profiles` even after homes are configured:
  an unlisted profile gets `E_NOT_FOUND` with an empty source, byte-identical for an
  existing and a non-existing profile. Unavailable data is never returned as an empty list.

## Single collector per install unit

One Hermes root is one install unit: every profile under `<root>/profiles/<name>` resolves to
the same shared data directory `<root>/plugin-data/hermes-fleetwatch/`. On first use the
plugin resolves the Hermes root with `hermes_constants.get_default_hermes_root()` (the same
`_hermes_root_of` mapping Hermes uses: `<root>/profiles/<name>` -> `<root>`, native
`~/.hermes` subpaths -> the native home, a custom `HERMES_HOME` -> itself) and creates
`<root>/plugin-data/hermes-fleetwatch/` with directory mode `0700` and `collector.lock` with
file mode `0600`. It then opens `collector.lock`, taking a non-blocking exclusive OS lock
(`fcntl.flock` on POSIX; `msvcrt.locking` fallback on Windows) held for the process
lifetime:

- **Leader** (acquired the lock): runs the normal tool implementation and, for
  `fleet_snapshot`, atomically writes the result (`temp` + `os.replace`) to `snapshot.json`
  (`{written_at, plugin_version, document}`).
- **Follower** (lock held elsewhere): never collects. `fleet_snapshot` reads only the
  leader's last snapshot and returns it with `state: stale`, `code: E_PARTIAL_NODE`,
  `reason` naming `collector_not_leader`, and `staleness_s`; every other tool returns an
  `unreachable` envelope with value `null` (never an empty list). With no snapshot yet or a
  corrupt snapshot the envelope is `unreachable` / `E_PARTIAL_NODE`. A follower in profile B
  of the same Hermes root therefore follows the leader in profile A.
- The OS lock is the only truth; there is no age-based stealing. A process that exits or
  releases the runtime allows the next process to become leader. After acquiring the lock
  the plugin verifies `os.fstat(fd)` still matches `os.stat(lock_path)` by inode/device; if
  the lock file was purged or replaced (unlink race) it closes the fd and retries once, then
  degrades to an error rather than leading on an orphaned inode.
- **Lock scope reporting:** `doctor` and `status` show `lock_scope` and the resolved
  `lock_path`. `scope=root` means the shared host-wide-per-root lock above. On Hermes
  versions where `hermes_constants.get_default_hermes_root` is unavailable, the plugin falls
  back to the public `plugins.plugin_storage.plugin_data_dir("hermes-fleetwatch")` API
  (which follows the active profile) and reports `scope=profile-fallback` with a visible
  `WARN` in `doctor` and a `lock_warning` in `status`; it never pretends that fallback is
  host-wide.
- **Error paths:** an unwritable/missing data directory or a lock open error returns a coded
  degraded envelope and a `doctor` failure; a snapshot cache write error is appended to the
  live leader result's `reason` without failing the read. A missing home in config is
  default-deny, not a crash.
- **Purge scope:** `purge-data` operates on the shared root directory, refuses while any
  process on the same Hermes root (any profile) holds the lock, refuses symlinked data
  directories or lock files, and deletes only `<root>/plugin-data/hermes-fleetwatch/`.

The plugin does not create a service unit, does not spawn background collectors and does
not auto-register hosts.

The collector lock is an OS advisory lock (`flock`, or `msvcrt.locking` on Windows, whose
1-byte range-lock semantics differ). Advisory locks are unreliable on network filesystems
(NFS/SMB): keep the Hermes root (and its `plugin-data/` directory) on a local disk,
otherwise two processes may both act as leader.

## Standalone collector boundary

The core snapshot path is deliberately usable with **no Hermes Gateway running**:

- `hermes-fleetwatch snapshot --homes <HERMES_HOME> --json` (and the other core CLI
  subcommands) runs against a synthetic or real `HERMES_HOME` without a Gateway process.
- In-process, the shared `mcp_server.tools.snapshot_document(cfg)` function is the same
  function the plugin and MCP server call; the plugin's lazy collector is only a lock +
  snapshot-cache wrapper around it.
- There is **no service unit in M4**. `hermes fleetwatch` and the plugin are invoked through
  an interactive Hermes process or a one-shot CLI command, and the collector leader is
  whichever process holds the lock for its lifetime.

This boundary is covered by tests that create a synthetic `HERMES_HOME` with a seeded dead
gateway lock and invoke both the plugin `fleet_snapshot` and the core CLI snapshot path
without starting a Gateway.

## Kanban hooks: deferred (not in M4)

M4 registers **no hooks** (`ctx.register_hook` is not called). Hook dispatch is optional in
the M4 brief and is deferred for these reasons:

- Hook registration is only declarable from Hermes's `VALID_HOOKS` list and adding a hook
  whose semantics are not verified by source would fail validation or risk load-time
  failures.
- A safe design would require a strictly non-blocking, in-memory bounded queue, fail-open
  error handling and no collector/file work during hook dispatch (registration already runs
  under Hermes's startup deadline).
- M4's read-only visibility is fully covered by the 18 tools, `/fleet` and
  `hermes fleetwatch`; no hook is required for polling or detection.

A future hook addition should be a separate opt-in change with a hook-name allowlist check,
in-memory queue tests and fail-open tests.

## Compatibility matrix

Verification labels: **VERIFIED-BY-SOURCE** = API and behavior checked against the local
Hermes source tree `/Users/eleven/.hermes/hermes-agent` (v0.23.6) and/or the read-only
validator module on a copied plugin under a temporary `HERMES_HOME`; **UNVERIFIED** = not
exercised on that target. No `hermes plugins install/enable/remove` command was run against
the real `~/.hermes` profile for these tests.

| Surface | Hermes 0.23.6 on this Mac (macOS) | Linux real host / CI | Contabo v1.0.2 |
| --- | --- | --- | --- |
| Plugin API (`register_tool`, `register_command`, `register_cli_command`, `get_config`, `check_fn`) | **VERIFIED-BY-SOURCE** against local v0.23.6 source; fake-ctx tests pass | **UNVERIFIED** on a real host/CI (no Hermes runtime in CI) | **UNVERIFIED** — public-diff notes only; host not accessed |
| Manifest (`plugin.yaml`, `provides_tools`, `config_schema`, `requires_hermes`) | **VERIFIED-BY-SOURCE**; in-process `validate_plugin_dir` on a copied plugin with temp `HERMES_HOME` (read-only; never against real profile) | **UNVERIFIED** (CI runs the local manifest checks + vendor parity only) | **UNVERIFIED** — public-diff notes only |
| Install resolution (`#plugin`, `--no-enable`) | **VERIFIED-BY-SOURCE** only (`hermes_cli/subcommands/plugins.py` + sparse checkout); install command not run against real profile | **UNVERIFIED** | **UNVERIFIED** |
| Single collector (`flock` leader/follower across profiles of one Hermes root) | **TESTED** locally with temp roots, fake/real `hermes_constants` resolution and multiple subprocesses on macOS | **UNVERIFIED** (POSIX `flock` expected to behave the same; multi-profile tests run in CI with a fake `hermes_constants`) | **UNVERIFIED** |
| Plugin-data storage (`<Hermes root>/plugin-data/hermes-fleetwatch/`), uninstall survival, hardened `purge-data` | **TESTED** with fake/real `hermes_constants`, fake `plugins.plugin_storage`, symlink refusal and local filesystem | **UNVERIFIED** on a real Hermes host | **UNVERIFIED** |
| Snapshot without Gateway (standalone boundary) | **TESTED** with synthetic `HERMES_HOME` and no Gateway process | **UNVERIFIED** on real host; synthetic tests run in CI | **UNVERIFIED** |
| `mcp` SDK absent from plugin import path | **TESTED** (subprocess import check); source `mcp_server/tools.py` is SDK-free | **UNVERIFIED** on Linux CI (same source/tests) | **UNVERIFIED** |

Notes on source vs earlier design assumptions (trust the source):

- The real tool inventory is **18** tools (not 14 as earlier design text said); the plugin
  registers exactly those names in `TOOL_NAMES`. Six additional `schema/fleet_*.json`
  descriptors exist but are not in `TOOL_NAMES` and are not registered.
- `plugin_data_dir()` is not quota-managed by Hermes (only `ctx.state` is); FleetWatch
  self-limits its cache to the snapshot/lock files.
- `config_schema` types accepted by the v0.23.6 validator are `str`, `int`, `float`, `bool`,
  `list`, `dict` (plus JSON-schema aliases) and `secret`; `plugin.yaml` uses the first six.
- Hermes v0.23.6 has no core `fleetwatch` command; the command is registered by the plugin
  via `ctx.register_cli_command`.
- `hermes config edit` / `hermes config show/get/set` is core config; schema-driven plugin
  settings editing is `hermes plugins config hermes-fleetwatch`.

## Testing and parity

```bash
uv run python scripts/vendor_plugin.py --check     # fails if plugin/hermes_fleetwatch drifts
uv run pytest -q tests/test_plugin_vendor.py tests/test_plugin_manifest.py \
  tests/test_plugin_register.py tests/test_plugin_runtime.py
```

`scripts/vendor_plugin.py` regenerates `plugin/hermes_fleetwatch/` from
`src/hermes_fleetwatch`; the vendored copy must never be hand-edited. `tests/test_plugin_manifest.py`
validates the manifest with a stdlib parser and, when a Hermes runtime interpreter is
discoverable via `hermes --print-runtime-command`, invokes Hermes's read-only
`hermes_cli.plugin_validate.validate_plugin_dir` in-process against a temp copy with a temp
`HERMES_HOME` (it skips only when no Hermes runtime is available, e.g. Linux CI without
Hermes). CI runs vendor parity and the plugin tests on a fresh runner without installing
into any real Hermes.

## Future: standalone Collector user service (not in M4)

M4 deliberately ships **no** service unit and no service installer. A future optional
standalone Collector user service could make collection independent of any interactive
Hermes process:

- a user-level unit (launchd LaunchAgent on macOS, systemd user unit on Linux) that owns
  `collector.lock`, polls on an explicit interval and writes `snapshot.json`;
- interactive Hermes processes would be followers by construction and read the service's
  last snapshot (the existing follower degraded-envelope path already supports this);
- it would require explicit operator opt-in, least-privilege read-only access, clean signal
  handling, coordination with `purge-data` (which already refuses while the lock is held),
  no credential reads and no automatic installation/registration.

That service is **out of scope for M4** and is not part of the plugin's current behavior.
