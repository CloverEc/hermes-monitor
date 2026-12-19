# Two-node runbook: Mac node + Omarchy/ThinkPad Hub (M5c slice 6)

Owner-run, minimal two-node deployment for FleetWatch federation.  Priority order:
**ThinkPad (Omarchy) = Hub, Mac = node**, with the existing Omarchy tunnel or
Tailscale carrying traffic.  Contabo joins later as a third node and is explicitly
out of scope for this first deployment.

> **Status:** every helper command below is covered by the synthetic-loopback suite
> (`tests/test_federation_slice6.py`) with throwaway certificates and synthetic homes.
> Steps that touch the real hosts, their real checkout, or the real tunnel have not
> been executed by an agent and are tagged **[SKETCH]**.  Nothing in this document is
> approval to run them; each gate needs the owner's explicit go-ahead.
>
> **Synthetic-only boundary for agents:** no agent may make host calls, read
> `~/.hermes` outside the repository, contact Tailscale admin, handle tokens/keys, or
> start a service for this rollout.  All evidence is owner-recorded.

## 0. Roles, paths and non-negotiables

| Role | Host | What runs there |
| --- | --- | --- |
| Hub | Omarchy / ThinkPad | `federation serve` foreground HTTPS listener; Hub state dir; TLS + consumer auth |
| Node | Mac | `federation node-run` foreground node loop; reads the Mac's existing `HERMES_HOME` |

Choose explicit absolute paths on each host and keep them out of `~/.hermes`:

```text
ON THINKPAD (Hub)   HUB_ROOT=/home/<owner>/fw-hub        # 0700
                    HUB_CFG=$HUB_ROOT/hub.json           # 0600
                    HUB_STATE=$HUB_ROOT/state            # 0700 (SQLite, keys, keyring, consumer auth)
                    HUB_TLS=$HUB_ROOT/tls                # 0700 (throwaway local CA + server/client certs)
                    FW_INVITE_DIR=$HUB_ROOT/invites      # 0700 (single-use invite files)
                    HUB_PORT=<port>                      # e.g. 8787 (loopback only)

TUNNEL ENDPOINT     HUB_TUNNEL_HOSTNAME=<Mac-facing hostname of the existing Omarchy tunnel>
                    TUNNEL_PORT=<Mac-facing port that forwards to ThinkPad 127.0.0.1:$HUB_PORT>

ON MAC (node)       MAC_ROOT=/Users/<owner>/fw-node      # 0700
                    MAC_CFG=$MAC_ROOT/node.json          # 0600
                    MAC_CORE=$MAC_ROOT/core.json         # 0600
                    MAC_ID=$MAC_ROOT/identity.json       # 0600
                    MAC_HOME=<absolute path to the Mac's existing HERMES_HOME>
                    HUB_COPY=$MAC_ROOT/hub-copy          # 0700; copied consumer-auth.json + mTLS files
                    MAC_TLS_CA=$HUB_COPY/ca.pem          # 0600
                    MAC_TLS_CERT=$HUB_COPY/client.pem    # 0600
                    MAC_TLS_KEY=$HUB_COPY/client.key     # 0600
                    COPIED_INVITE=$HUB_COPY/mac-invite.json  # 0600
```

Rules:

- Helpers write **only** to the explicit paths passed, create files `0600` and new
  directories `0700`, refuse relative paths, symlinks, hard links, and existing files.
  They never overwrite: if a file already exists, pick a fresh path or roll back first.
- Helpers never install packages, never open a listener, never install a service unit,
  and never discover config/env/credentials.  Only `federation serve` listens (and
  only when started by the owner); `node-run` opens no listener.
- Keep Hub bound to `127.0.0.1` and let the existing Omarchy tunnel (or Tailscale)
  forward to it.  Do not pass `--allow-non-loopback`; no plain-HTTP mode exists.
  The tunnel must expose `https://$HUB_TUNNEL_HOSTNAME:$TUNNEL_PORT/v1` from the Mac
  and forward it to ThinkPad `127.0.0.1:$HUB_PORT`; use that same URL for both the
  Mac node (`--hub-url`) and the Mac consumer auth (`--consumer-hub-url`).
- Tokens, invite envelopes, identities and TLS private keys are written to files only;
  `--json` summaries redact them.  Never paste a token, invite file, seed, or key into
  chat, tickets, or shell history.  Do not `cat` those files.

## 1. Gate table (owner approval required)

| Gate | When | Owner must confirm |
| --- | --- | --- |
| G0 preflight | before any write | read-only checks captured; ports/tunnels understood |
| G1 Hub init | before `hub-init` | explicit paths on ThinkPad, port free, no existing files overwritten |
| G2 invite + join | before `invite` / `join` | one invite per node, token delivered out-of-band, no logs contain it |
| G3 foreground start | before starting Hub `serve` / node `node-run` | manual foreground only, no service/daemon/auto-start |
| G4 read acceptance | before MCP bridge reads | MCP client still pointing at local Mac home by default |
| G5 rollback / revoke | before cleanup or revocation | exact paths listed; revoke before delete; keep evidence |
| G6 Contabo | later | separate change; not part of this runbook |

## 2. Read-only preflight (no writes, no secrets printed)

Run on each host; capture output to an owner-named evidence file.

```sh
# [SKETCH] ThinkPad (Omarchy) and Mac
date -u +%Y-%m-%dT%H:%M:%SZ
python3 --version
uv --version
uname -srm
```

```sh
# [SKETCH] On the host with the checkout: confirm working tree and expected commit
cd <FW_REPO>
git rev-parse HEAD
git status --short
```

```sh
# [SKETCH] Tool inventory stays at 18 and the server parses in --check mode
# (uses the checkout venv; no listener is opened and no home is modified)
<FW_REPO>/.venv/bin/hermes-fleetwatch-mcp --check \
  --homes <absolute-hermes-home-path>
```

```sh
# [SKETCH] Ports and tunnel, read-only.  Pick HUB_PORT that is free on ThinkPad,
# and confirm the existing tunnel forwards the chosen local port to the Mac side.
lsof -nP -iTCP:<HUB_PORT> -sTCP:LISTEN || true        # macOS
ss -ltn 'sport = :<HUB_PORT>' || true                 # Linux/Omarchy
```

Record: hostname, UTC time, commit SHA, `--check` summary (tools=18, federation
status), port state, tunnel state.  Stop if `--check` reports fewer/more than 18 tools,
if the port is already held by an unrelated process, or if federation extras are absent.

## 3. Create throwaway local TLS, Hub config and consumer auth on ThinkPad

`hub-init` generates a local CA, server cert (SANs: `localhost`, `127.0.0.1`, plus any
`--tls-hostname` you pass), client cert, Hub Ed25519 key, cursor keyring, consumer auth
file, and the Hub config.  It prints a redacted JSON summary with the Hub fingerprint;
the consumer token is written only into `$HUB_STATE/consumer-auth.json`.

Pass `--consumer-hub-url "https://$HUB_TUNNEL_HOSTNAME:$TUNNEL_PORT/v1"` so the
consumer auth written to `$HUB_STATE/consumer-auth.json` points at the Hub through the
existing Omarchy tunnel.  Without this flag `hub-init` records the loopback default
`https://127.0.0.1:$HUB_PORT/v1`, which only works on the ThinkPad itself and fails from
the Mac consumer.  `--consumer-rate-limit 240` is an explicit **pilot override** for
this two-node runbook; the contract default is `30` requests per rolling 60 seconds
(see `docs/federation.md`).  Keep the override only for the pilot and record it in the
evidence file.

```sh
# [SKETCH] ThinkPad, after G1.  Use explicit paths; no existing file may be present.
uv run --project <FW_REPO> --extra federation hermes-fleetwatch federation hub-init \
  --config "$HUB_CFG" \
  --state-dir "$HUB_STATE" \
  --hub-id fw-hub-<short-name> \
  --listen-host 127.0.0.1 \
  --listen-port <HUB_PORT> \
  --consumer-id fw-mcp-consumer \
  --consumer-hub-url "https://$HUB_TUNNEL_HOSTNAME:$TUNNEL_PORT/v1" \
  --consumer-rate-limit 240 \
  --node-key <MAC_NODE_KEY_HEX32> \
  --board <BOARD_SLUG> \
  --profile <PROFILE_SLUG> \
  --tls-dir "$HUB_TLS" \
  --tls-hostname "$HUB_TUNNEL_HOSTNAME" \
  --json
```

Notes:

- The Hub process still binds loopback only (`listen_host: 127.0.0.1`); `hub-init`
  opens no listener.  The existing tunnel is what reaches it: traffic to
  `$HUB_TUNNEL_HOSTNAME:$TUNNEL_PORT` from the Mac is forwarded to ThinkPad
  `127.0.0.1:$HUB_PORT`.  The generated server certificate includes
  `$HUB_TUNNEL_HOSTNAME` as a DNS SAN via `--tls-hostname`.
- `MAC_NODE_KEY_HEX32` is a 32-character lowercase hex identifier chosen once for the
  Mac node (synthetic/demo choice is fine); the Omarchy Hub authorizes it in the
  consumer scope and later node export.
- Save the printed `hub_fingerprint` (format `sha256:<hex>`) — it is pinned into the
  Mac node config and checked by the MCP bridge.
- Verify modes without printing contents:

```sh
# [SKETCH] ThinkPad
stat -c '%a %n' "$HUB_CFG" "$HUB_STATE/hub-key.json" "$HUB_STATE/consumer-auth.json" \
  "$HUB_TLS/ca.pem" "$HUB_TLS/server.pem" "$HUB_TLS/server.key" \
  "$HUB_TLS/client.pem" "$HUB_TLS/client.key"     # Linux/Omarchy
```

All must be `600`; `$HUB_STATE` and `$HUB_TLS` must be `700` (`stat -c '%a %n'`).

## 4. Issue one single-use invite per node

```sh
# [SKETCH] ThinkPad, after G2.  Token goes only to --out; do not print the file.
uv run --project <FW_REPO> --extra federation hermes-fleetwatch federation invite \
  --config "$HUB_CFG" \
  --out <FW_INVITE_DIR>/mac-invite.json \
  --node-key <MAC_NODE_KEY_HEX32> \
  --home-rel <MAC_HOME_REL> \
  --json
```

The invite is single-use and expires.  Transfer it out-of-band (owner-controlled
copy) and delete/roll back afterwards.  Repeat with distinct paths if a second node is
added later; never reuse the Mac invite.

## 5. Create Mac node config and join (mTLS)

Copy the `hub_fingerprint` value verbatim from the `hub-init --json` summary (it already
has the `sha256:` prefix; do not add another).  `--config`, `--core-config`, `--identity`
are new paths; `node-init` writes them 0600 and refuses overwrite.

```sh
# [SKETCH] Mac, after HUB_TUNNEL_HOSTNAME:TUNNEL_PORT is the tunnel https endpoint ending in /v1.
uv run --project <FW_REPO> --extra federation hermes-fleetwatch federation node-init \
  --config "$MAC_CFG" \
  --core-config "$MAC_CORE" \
  --identity "$MAC_ID" \
  --node-key <MAC_NODE_KEY_HEX32> \
  --home-rel <MAC_HOME_REL> \
  --hub-url "https://$HUB_TUNNEL_HOSTNAME:$TUNNEL_PORT/v1" \
  --hub-fingerprint "<HUB_FINGERPRINT_FROM_HUB_INIT>" \
  --home "$MAC_HOME" \
  --board <BOARD_SLUG> \
  --profile <PROFILE_SLUG> \
  --json
```

Create `$HUB_COPY` (`0700`) on the Mac and copy, via the owner's secure channel, the
ThinkPad files `$FW_INVITE_DIR/mac-invite.json`, `$HUB_STATE/consumer-auth.json`,
`$HUB_TLS/ca.pem`, `$HUB_TLS/client.pem` and `$HUB_TLS/client.key` to
`$COPIED_INVITE`, `$HUB_COPY/consumer-auth.json`, `$MAC_TLS_CA`, `$MAC_TLS_CERT` and
`$MAC_TLS_KEY`.  The copied `consumer-auth.json` already contains the tunnel `hub_url`
written by `--consumer-hub-url`; do not edit it.  Keep all copied files `0600` and
never print their contents.

```sh
# [SKETCH] Mac, after transferring the invite and copying the mTLS client material
# from ThinkPad through the owner's secure channel.
uv run --project <FW_REPO> --extra federation hermes-fleetwatch federation join \
  --config "$MAC_CFG" \
  --invite-file "$COPIED_INVITE" \
  --ca-file "$MAC_TLS_CA" \
  --cert-file "$MAC_TLS_CERT" \
  --key-file "$MAC_TLS_KEY" \
  --json
```

Verify `node.json`, `core.json`, `identity.json`, copied consumer auth/CA/cert/key are
`0600` and `join --json` reports `state: connected`, protocol `1.1`.  Re-running `join` with the
same already-enrolled identity must fail closed; do not delete the identity to retry.

## 6. Start both foreground processes (manual, no services)

Terminal A on ThinkPad (Hub; keeps running in foreground):

```sh
# [SKETCH] ThinkPad, after G3.  Binds 127.0.0.1 only unless owner explicitly approves otherwise.
uv run --project <FW_REPO> --extra federation hermes-fleetwatch federation serve \
  --config "$HUB_CFG"
```

Terminal B on Mac (node loop; keeps running in foreground, Ctrl-C to stop):

```sh
# [SKETCH] Mac, after G3.  No listener is opened by node-run.
uv run --project <FW_REPO> --extra federation hermes-fleetwatch federation node-run \
  --config "$MAC_CFG" --core-config "$MAC_CORE" \
  --ca-file "$MAC_TLS_CA" --cert-file "$MAC_TLS_CERT" --key-file "$MAC_TLS_KEY"
```

If the node log reports session loss (`E_SESSION_UNKNOWN`), it re-hellos with backoff;
if it reports `E_REVOKED`, stop and follow rollback.  Use the existing Omarchy tunnel
or Tailscale ping as the owner's transport health check; do not expose the Hub port
publicly.

## 7. Read-only acceptance through the 18 MCP tools

Start the MCP bridge on the Mac, pointing at the local Mac home by default and adding
the Hub consumer bridge only via explicit files:

```sh
# [SKETCH] Mac MCP client command.  Keep the ordinary local config/homes unchanged;
# add the four consumer flags below (explicit paths, no env discovery).
<FW_REPO>/.venv/bin/hermes-fleetwatch-mcp \
  --config "$MAC_CORE" \
  --consumer-config "$HUB_COPY/consumer-auth.json" \
  --consumer-tls-ca "$MAC_TLS_CA" \
  --consumer-tls-cert "$MAC_TLS_CERT" \
  --consumer-tls-key "$MAC_TLS_KEY" \
  --consumer-timeout-s 30 --check
```

`--check` must report 18 tools, consumer configured, `hub_bridge.configured=true`,
`tls_ready=true`, and no refusal.  Then in the MCP client call the existing tools with
`node_key=<MAC_NODE_KEY_HEX32>`:

- `fleet_boards`, `fleet_tasks` (`board`), `fleet_task_detail` (`board`,`task_id`),
  `fleet_agents`, `fleet_sessions` (`profile`), `fleet_session_messages` /
  `fleet_session_relations` (`profile`,`session`)
- Calls **without** `node_key` must return exactly the same local results as before
  (no `via:"hub"`, source stays local).

Acceptance checks (all must pass; mark evidence under the owner's naming scheme):

1. Both-node reads: from the Mac client, the Mac node and (when a second node is
   joined) every allowed node return `state:"ok"` with `via:"hub"`, `node_key` set,
   `source:"hub/<node_key>"`; no absolute home path and no token appears in responses.
2. Denied == not_found (no-oracle): `fleet_tasks` for a board outside the export
   allowlist and for a nonexistent board return the identical envelope shape
   (`state:"unknown"`, same code/reason/value); `ALLOWLIST` never appears.
3. Disconnect: stop `node-run` on a node.  Reads for that node become
   `state:"unreachable"` (`value:null`, `live:false`, never `empty` or `stopped`);
   other nodes stay readable.
4. Revoked consumer: `federation revoke --config "$HUB_CFG" --consumer-id
   fw-mcp-consumer`; subsequent `node_key` reads fail closed (`state:"unknown"`,
   `value:null`, 401-coded), while local non-`node_key` reads still work.
5. Worker-stopped vs host-unreachable: targeted `fleet_workers` durable-evidence
   query for a task with a completed run returns `state:"stopped"` only while the
   node loop is connected; after stopping the node loop the same targeted query
   returns `state:"unreachable"`, never `stopped` or `empty`.  (The frozen
   18-tool `fleet_workers` schema has no `task_id` input; this targeted check is
   proven at the bridge provider in slice 6 tests.)
6. Hub down: stop ThinkPad `serve`; `node_key` reads return
   `state:"unreachable"` (`E_TRANSPORT_UNAVAILABLE`), never local fallback.

## 8. Rollback and revocation

Stop foreground processes first (Ctrl-C in both terminals); nothing auto-restarts.

```sh
# [SKETCH] ThinkPad: revoke the consumer, or a node, at the explicit Hub config.
uv run --project <FW_REPO> --extra federation hermes-fleetwatch federation revoke \
  --config "$HUB_CFG" --consumer-id fw-mcp-consumer --json

# [SKETCH] Or revoke the Mac node by its 32-hex node_key.
uv run --project <FW_REPO> --extra federation hermes-fleetwatch federation revoke \
  --config "$HUB_CFG" --node-key <MAC_NODE_KEY_HEX32> --json
```

Then remove only the explicit paths you created (never `~/.hermes`, never a wildcard):
`$HUB_ROOT` on ThinkPad when no longer needed, `$MAC_ROOT` and copied invite/TLS
files on the Mac.  Remove the copied `consumer-auth.json` from the Mac client config
first so the bridge fails closed.  Preserve evidence files before deletion; keep the
local MCP `--config "$MAC_CORE"` and confirm local reads still work without `node_key`.

## 9. Drill checklist (owner-run, record pass/fail + evidence file)

- [ ] D1 preflight `--check` shows 18 tools; extras present; port free.
- [ ] D2 `hub-init` files exist with modes `600`, dirs `700`; re-running refuses overwrite.
- [ ] D3 invite is single-use; rejoin with a fresh identity path fails closed.
- [ ] D4 `serve` bound to loopback; tunnel/Tailscale path reaches it; no plain HTTP.
- [ ] D5 `node-run` connects (protocol 1.1) and serves every allowed MCP read tool.
- [ ] D6 no-`node_key` MCP reads unchanged (local non-regression).
- [ ] D7 denied board equals not-found board (no oracle, no allowlist leak).
- [ ] D8 stop node loop ⇒ unreachable; other node unaffected; restart ⇒ ok.
- [ ] D9 revoke consumer ⇒ node-key calls fail closed; local reads still ok.
- [ ] D10 bucket worker-stopped vs host-unreachable as in acceptance check 5.
- [ ] D11 stop Hub ⇒ unreachable with `E_TRANSPORT_UNAVAILABLE`; no local fallback.
- [ ] D12 rollback: revoke + stop processes + delete only explicit paths.

## 10. Still needs owner action / known limits

- Real-host preflight, TLS material distribution, and tunnel verification are
  **[SKETCH]** and untested; the owner executes them under gates G0–G5.
- `hub-init` writes a locally generated CA/server/client bundle (90-day validity) for
  this minimal setup; a production PKI/rotation ceremony is a later change.
- The runbook passes `--consumer-rate-limit 240` as a documented two-node pilot override
  (contract default is 30 requests per rolling 60 seconds).  Remove the flag to return to
  the contract default; the value is stored in the Hub config consumer entry and echoed
  as `consumer_rate_limit_per_min` in the redacted `hub-init --json` summary.
- Service units remain text-only templates (`federation template`); no daemon,
  launchd, systemd, or auto-start is installed by these helpers.
- Contabo third node, automated enrollment/rotation, and UI panels remain out of
  scope for M5c slice 6.
