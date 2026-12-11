# Ops update (M3.3)

`ops/update_fleetwatch.py` is the supported way to update a FleetWatch ops checkout and prove
the MCP surface still works afterwards. It is standard-library-only (no new dependencies), it
never writes to monitored Hermes state, and it never restarts a service.

The script is **not** part of the MCP tool surface and does not import the package: it runs
from a plain checkout with `git` and `uv` on `PATH`, so it can still plan or roll back an
update when the package itself is broken.

## Quick start

```bash
# 1. See exactly what would happen. This is the default mode and has no side effects.
uv run python ops/update_fleetwatch.py --plan

# 2. Update, validate the MCP tool set, and append one journal line.
#    --config is required so both the --check and the stdio probe use the real configuration.
uv run python ops/update_fleetwatch.py --run --config ~/.config/hermes-fleetwatch/config.json

# 3. Re-run only the MCP validation against the current checkout.
uv run python ops/update_fleetwatch.py --check-after --config ~/.config/hermes-fleetwatch/config.json

# 4. Roll back to a recorded pre-update commit (defaults to the newest journal entry).
uv run python ops/update_fleetwatch.py --rollback
uv run python ops/update_fleetwatch.py --rollback --sha <pre_sha>
```

`--json` makes any mode machine-readable. `--ops PATH` targets a checkout other than this
repository; `--journal PATH` overrides the journal location.

## What `--run` does

Steps run in this order, and the journal records each one:

| # | step | action |
| --- | --- | --- |
| 1 | `record_pre_sha` | `git rev-parse HEAD` — the rollback anchor, captured before anything changes |
| 2 | `check_clean` | `git status --porcelain`; a dirty checkout aborts here, before any pull |
| 3 | `git_pull_ff_only` | `git pull --ff-only` — never a merge, never a rebase, never a force |
| 4 | `uv_sync_locked` | `uv sync --extra mcp --locked` |
| 5 | `mcp_tool_validation` | `--check` must pass **and** an `initialize` + `tools/list` stdio probe must advertise exactly the 11 expected tools |
| 6 | `tunnel_service_restart` | skipped unless double-gated; even then it only prints a command |
| 7 | `connectivity_check` | when config `http.enabled` is true, a TCP connect to `http.host:http.port`; otherwise an honest `skipped` |

A failure in steps 4, 5 or 7 triggers the rollback path: `git checkout <pre_sha>` followed by
`uv sync --extra mcp --locked`, and the journal records `result: "rolled_back"` plus
`rollback_sha`. A failure in step 3 only rolls back if HEAD actually moved.

The script never runs `git reset --hard`, never runs `git fetch --force`, never rewrites
history, and never invokes a shell (`subprocess` is called with an argument list).

## Safety invariants

- **Dirty checkout means abort.** `check_clean` runs before `git pull`. The journal records
  `result: "aborted"` with the first porcelain line as the reason; the exit code is non-zero.
- **Fast-forward only.** A diverged branch fails the step rather than creating a merge commit.
- **No secrets.** The script never opens `~/.hermes/auth.json`, any `.env`, or a config's
  secret values. Everything printed or journalled goes through redaction: paths under `$HOME`
  become `~/…`, and credential-shaped strings (API keys, GitHub tokens, Slack tokens, bearer
  headers, PEM private keys) become `[redacted-credential]` / `[redacted-private-key]`.
- **No service control.** See the owner-approval boundary below.
- **No writes to monitored state.** The only files it creates are the update journal and
  whatever `uv sync` writes inside the checkout (`.venv`, lock metadata).

## Owner-approval boundary for the tunnel restart

`--restart-service` on its own does nothing except record a `refused` step. The restart step
needs **both** gates:

1. `--restart-service`, and
2. `FLEETWATCH_OWNER_APPROVED=1` in the environment.

Even with both gates set, the script **prints** the command and exits; it does not execute it:

```
launchctl kickstart -k gui/$(id -u)/sh.brew.tunnel-client
```

This is deliberate. The tunnel client is shared production infrastructure (`sh.brew.tunnel-client`
is the Homebrew service label), a restart briefly drops every tunnel consumer, and the service
is owner-operated. The script's job is to make the correct command obvious and auditable, not
to take that decision. Run the printed command yourself when the owner has approved the
window, then run `--check-after` to confirm the MCP surface is still healthy.

The update itself preserves the tunnel ID, its credentials and the Claude/ChatGPT connector
configuration: none of them live in this repository, and no step rewrites them. Re-registering
the tunnel is **not** required in principle after an update.

## Update journal

`--run` and `--rollback` append one JSON object per line to `ops/update-log.jsonl` (override
with `--journal`). The journal is append-only, is git-ignored in this repository, and is not
committed by the script. Its own untracked file never counts as a dirty checkout, so a second
update does not abort on the first update's journal.

```json
{"ts_utc":"2026-12-11T08:20:01Z","repo":"~/work/ops","pre_sha":"<40-hex>","post_sha":"<40-hex>","steps":[{"name":"record_pre_sha","status":"ok","duration_ms":12},{"name":"check_clean","status":"ok","duration_ms":9}],"result":"ok"}
```

Required fields: `ts_utc`, `repo`, `pre_sha`, `post_sha`, `steps` (each `name`, `status`,
`duration_ms`, optional scrubbed `reason`), `result`. `rollback_sha` is present when the
result is `rolled_back`. `result` is one of `ok`, `aborted`, `failed`, `rolled_back`,
`rollback_failed`.

## After an update: ChatGPT / Claude tool re-discovery

New or changed tools are visible without re-registering the tunnel:

- **stdio clients** (Claude Desktop, a local agent) read the tool list on each server start.
  Restart the client (or its MCP server process) and it will see the new `tools/list`.
- **ChatGPT connectors / tunnel clients** re-list tools when the connector reconnects. If a
  chat keeps a cached tool list, start a new conversation or reconnect the connector; the
  tunnel ID and auth are unchanged, so there is nothing to re-register.
- If the update *removes* a tool, a client that cached the old list may show a stale call for
  one turn; a reconnect clears it.

## Exit codes and limits

| code | meaning |
| --- | --- |
| `0` | plan printed, check passed, update `ok`, or a standalone `--rollback` succeeded |
| `1` | aborted, failed, rolled back (an update that needed rollback is still a failed update), or rollback failed |
| `2` | usage error (missing `--config`, missing `--ops`, no rollback target) |

Known limits, stated rather than guessed:

- The connectivity step understands **JSON** config only (the format `--config` already
  requires). If the file is not readable JSON it records `skipped` instead of inventing a
  failure; the MCP stdio probe has already validated the server by then.
- The HTTP connectivity probe is a TCP connect. It proves the listener is reachable; it does
  not mint a bearer token or call a tool over HTTP.
- The script updates **this checkout**. It does not upgrade `uv`, the tunnel client, or any
  Homebrew formula, and it does not manage launchd beyond printing the approved command.
- It is POSIX-oriented (it uses `os.getuid()` only when printing the launchctl command); the
  update, validation and journal paths are platform-neutral.

Tests for this artifact live in `tests/test_ops_update.py` and use throwaway git repositories
plus PATH shims, so they never touch a real checkout, a real `uv`, or a real service.
