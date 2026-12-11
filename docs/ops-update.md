# Ops update (M3.3)

`ops/update_fleetwatch.py` is the supported way to update a FleetWatch ops checkout and prove
the MCP surface still works afterwards. It is standard-library-only (no new dependencies), it
never writes to monitored Hermes state, and it never restarts a service.

The script is **not** part of the MCP tool surface. It runs from a plain checkout with `git` and
`uv` on `PATH`, so it can still plan or roll back an update when the package itself is broken.
Its only package import is the stdlib-only redactor, `hermes_fleetwatch.core.redact.redact_text`,
resolved through a `sys.path` bootstrap relative to the script file (`../src`); if that import
fails, a full local mirror of the same rules and markers (AKIA, JWT, Basic, URL-userinfo and
`key=value` credentials included) is used, pinned byte-for-byte against the shared redactor by a
test. No third-party dependency is added, and the MCP server, the `mcp` extra and the monitored
Hermes state are never imported or opened.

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
| 1 | `record_pre_branch` | `git symbolic-ref --quiet --short HEAD` — the branch rollback re-attaches; a detached HEAD is refused here |
| 2 | `record_pre_sha` | `git rev-parse HEAD` — the rollback anchor, captured before anything changes |
| 3 | `check_clean` | `git status --porcelain`; a dirty checkout aborts here, before any pull |
| 4 | `git_pull_ff_only` | `git pull --ff-only` — never a merge, never a rebase, never a force |
| 5 | `uv_sync_locked` | `uv sync --extra mcp --locked` |
| 6 | `mcp_tool_validation` | `--check` must pass **and** an `initialize` + `tools/list` stdio probe must advertise exactly the 11 expected tools |
| 7 | `tunnel_service_restart` | skipped unless double-gated; even then it only prints a command |
| 8 | `connectivity_check` | when config `http.enabled` is true, a TCP connect to `http.host:http.port`; otherwise an honest `skipped` |

A failure in steps 5, 6 or 8 triggers the rollback path, which re-attaches the branch (see
below) and then runs `uv sync --extra mcp --locked`; the journal records
`result: "rolled_back"` plus `rollback_sha`. A failure in step 4 only rolls back if HEAD
actually moved.

`--run` refuses to start on a detached HEAD: step 1 fails with a message that points at
`--rollback` or at `git switch -c <branch>` / `git switch <branch>` to re-attach manually. It
cannot fast-forward a branch that is not checked out, so failing there is the honest outcome.

The script never runs `git reset --hard`, never runs `git fetch --force`, never rewrites
history, and never invokes a shell (`subprocess` is called with an argument list).

## Rollback and branch re-attach

`--rollback` first repeats `check_clean`: a dirty checkout aborts it exactly like `--run`, and
no file is touched. Then it does four things, in this order:

1. `git checkout <pre_sha>` — a detached checkout of the recorded anchor (`rollback_checkout`).
2. `git branch -f <pre_branch> <pre_sha>` — while HEAD is detached this moves **only the local
   branch pointer** to the anchor (`rollback_branch_move`). It is not a history rewrite, it is
   not `reset --hard`, it never pushes, and it never touches working-tree files.
3. `git checkout <pre_branch>` — HEAD is attached again, at the anchor (`rollback_reattach`).
4. `uv sync --extra mcp --locked` — the environment matches the anchor (`rollback_sync`).

Step 3 is the point of the design: a checkout left detached cannot be fast-forwarded, so the
next `--run` would fail at `git pull --ff-only` with "not currently on a branch". Re-attaching
means the environment is immediately re-updatable. The branch name comes from the journal's
`pre_branch`, written by step 1 of `--run`; `--rollback --sha` looks the branch up by that sha
and falls back to the currently checked-out branch.

Two consecutive bare `--rollback` calls (no `--sha`) therefore **toggle** between the two most
recent anchors: a rollback line journals `pre_sha` as the commit HEAD pointed at *before* that
rollback, so the next bare `--rollback` sees that newer commit as the newest anchor and returns
to it. This is deliberate undo, not a no-op; pass `--sha <pre_sha>` to target one commit
explicitly.

Every failure mode is non-destructive:

| situation | behaviour |
| --- | --- |
| working tree dirty | `result: "aborted"`, only `rollback_check_clean` is journalled, files untouched, exit `1` |
| HEAD detached and no branch recoverable | usage error, exit `2`, nothing checked out or moved — the message names `git switch -c <branch> <sha>` |
| `git checkout` / `git branch -f` fails | `result: "rollback_failed"`, exit `1`; no `reset --hard` fallback exists |

### Recovering a checkout that was rolled back by the old behaviour

Before this change `--rollback` stopped after `git checkout <pre_sha>`, leaving HEAD detached.
Such a checkout still has the right commit but is unusable for `--run`. Choose one:

```bash
# Preferred: let the journal decide. It records the branch, moves the pointer, re-attaches.
uv run python ops/update_fleetwatch.py --rollback --sha <pre_sha>

# If no journal entry exists (or you want to do it by hand), pick the branch you want back:
git -C <ops> switch -c <branch> <pre_sha>   # create it at the current commit
# or, when the branch already exists at that sha:
git -C <ops> switch <branch>
```

After either path `git symbolic-ref --quiet --short HEAD` prints the branch name and a plain
`--run` fast-forwards normally. No step requires `reset --hard`, a force-push, or manual file
surgery.

## `--json` output contract

With `--json` the machine-readable document is the **only** thing on stdout; `json.loads` on
stdout is always safe. Human text — the plan banner line, progress notes, the owner-approved
restart notice, the `update result: …` one-liner and every error message — goes to stderr.
Without `--json`, both go to stdout as before. The four modes behave identically here:
`--plan`, `--run`, `--check-after`, `--rollback`.

Usage errors are covered too. A missing `--config`, a `--config` that is not a file, or an
`--ops` that is not a directory still exits `2`, and under `--json` it also writes exactly one
document to stdout:

```json
{"ok": false, "result": "usage_error", "error": {"code": "E_USAGE", "message": "…"}}
```

The human usage banner stays on stderr. Without `--json` the same usage error is stderr-only and
stdout is empty, as before.

## Safety invariants

- **Dirty checkout means abort.** `check_clean` runs before `git pull`, and `--rollback` runs
  the same check first. The journal records `result: "aborted"` with the first porcelain line as
  the reason; the exit code is non-zero and no file is touched.
- **Fast-forward only.** A diverged branch fails the step rather than creating a merge commit.
- **No secrets.** The script never opens `~/.hermes/auth.json`, any `.env`, or a config's
  secret values. Everything printed or journalled goes through the shared redactor
  (`hermes_fleetwatch.core.redact.redact_text`): paths under `$HOME` become `~/…`,
  credential-shaped strings become `REDACTED`, and a complete PEM private-key block — including
  `OPENSSH`, `RSA`, `EC` and `ENCRYPTED` — becomes `[REDACTED:PEM]`. The PEM rule runs first and
  fails closed: an unterminated `BEGIN … PRIVATE KEY` masks everything after it.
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
{"ts_utc":"2026-12-11T08:20:01Z","repo":"~/work/ops","pre_sha":"<40-hex>","pre_branch":"main","post_sha":"<40-hex>","steps":[{"name":"record_pre_branch","status":"ok","duration_ms":11},{"name":"record_pre_sha","status":"ok","duration_ms":12}],"result":"ok"}
```

Required fields: `ts_utc`, `repo`, `pre_sha`, `pre_branch`, `post_sha`, `steps` (each `name`,
`status`, `duration_ms`, optional scrubbed `reason`), `result`. `pre_branch` is the branch HEAD
pointed at when the run started, and is what `--rollback` re-attaches; it is `null` only on the
line for a run that refused a detached HEAD. `rollback_sha` is present when the result is
`rolled_back`. `result` is one of `ok`, `aborted`, `failed`, `rolled_back`, `rollback_failed`.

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
| `2` | usage error (missing `--config`, `--config` that is not a file, `--ops` that is not a directory, no rollback target, or a rollback from a detached HEAD with no branch to re-attach) |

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
