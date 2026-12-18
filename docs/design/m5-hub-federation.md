# M5 — FleetWatch Hub / Tailscale Federation Design (FROZEN CONTRACT)

**Status:** FROZEN CONTRACT — M5a design only. Docs-only; no implementation, no network, no real
connection, no credential issuance, no Tailscale/service changes, no real-host install. See
"NOT approved / not started" at the end.
**Date:** 2026-12-18 (JST)
**Branch:** `docs/m5-hub-design` (worktree `branches/m5d`; PR #35, Draft)
**Base:** `origin/main` `3518cae0643fa192dbbe58132fdd462bb0f5825f`; design commit `d29f8d1`;
frozen at `a1f3655` (REVIEW, REVIEW2, and REVIEW3 amendments applied on top; see contract §10)
**Normative wire/limits companion:** [`m5-contract.md`](m5-contract.md) — message schemas, auth
header, error codes, state machine, provisional numbers, contract test list. If this document and
the contract disagree, the contract is normative for wire format and numeric limits.

## 0. Verification legend and evidence

- **VERIFIED-RESEARCH:** checked in `research/M5-PRIMARY-SOURCE-VERIFICATION-20261218.md`
  (fetch date 2026-12-18) against Tailscale official docs, Tailscale public source `main` at
  `4c8d345da084de3d57aca45e35e72b446432c74d`, public `NousResearch/hermes-agent` source/releases
  (`v1.0.2`, released 2026-12-11), and local Hermes checkout `v0.23.6`
  (`a6d60eda2aa6d0bf59189a79647ca8e35600a141`).
- **VERIFIED-REPO:** read from this repository's `docs/`, `DESIGN.md`, and M4 `docs/plugin.md`
  on branch `feature/fm4-native-plugin` (worktree `../fm4`). No live Hermes profile, real
  credential, tailnet, or remote host was accessed.
- **UNVERIFIED (carried from report §6):** Serve HTTP/1.1 long-poll timeout/buffering limits
  (source inspection only, not a versioned contract); Serve certificate renewal; LocalAPI
  `/localapi/v0/whois` (undocumented — do not use); Funnel default state (official pages
  conflict); Contabo host runtime (Tailscale version, DERP path, Python, `cryptography`, live
  plugin load, actual `state.db` schema 35); M4 plugin behavior on v1.0.2 (source-compatible on
  inspected APIs, no host end-to-end test); Tailnet Lock topology. **UNVERIFIED-HOST:**
  ThinkPad/Omarchy Linux, Contabo Linux, and all real install/outage/revocation procedures.
- **VERIFIED-REPO identity/boundary facts:** `node_key` = `install_id` (32 lower-hex, per Hermes
  install root), `node_key_scope={node_key, home_rel}`, `home_rel`, `version_segment`,
  `durable`, `provisional`, `ambiguous`; legacy `node_id` string stays byte-preserved (DESIGN
  §3.1, FM-39 docs). Missing `install_id` is `provisional` and never joins; same `node_key`
  with different hostname is `ambiguous` and never merged. Envelope states are
  `ok|stale|unreachable|empty|unknown`; `empty` requires a successful zero-row read and
  `code: null` (DESIGN §3.2, §3.3). M4 plugin: 18 tools, default-deny, single collector per
  `HERMES_HOME` install unit via `collector.lock`; leader writes `snapshot.json` under
  `<HERMES_HOME>/plugin-data/hermes-fleetwatch/`; follower serves only the leader's cached
  snapshot (`stale`/`E_PARTIAL_NODE`) and `unreachable` for other tools; no service unit in M4
  (`docs/plugin.md`). Session/history reads enforce allowlists, redaction before slicing,
  per-chunk caps, byte budgets, keyset cursors, coded errors (DESIGN §5.9, FM-44 in
  `docs/config.md`; `sessions.response_budget_bytes` default 65536, max 262144).

## 1. Goals and non-goals (owner-approved decisions encoded)

### 1.1 Goals

1. **ONE Hub** (ThinkPad/Omarchy Linux primary; alternate) fronts its read-only data through the **existing FleetWatch MCP** — no additional MCP servers/entries. The common **read-only** `hub_*` tool family on that MCP (also CLI) enforces per-consumer scopes (consumer token/scopes: which nodes/boards/profiles, summary vs detail).
2. Mac and Contabo run **Node plugin/bridge only** (no Hub role); ThinkPad itself is also a Node (separate install-unit identity; may colocate Hub + Node). Every Hermes may read allowed Hub info through the one common `hub_*` surface, never wider than the node-local allowlist.
3. **Node→Hub outbound HTTPS only** (HTTP/1.1 long-poll + POST initial transport). No listening ports opened by FleetWatch on nodes; no SSH key distribution. Tailscale private network is network perimeter, **not trusted as sole authentication**.
4. **App-level auth:** Ed25519 request signing (method, path, ts, nonce, sha256(body), node_key, credential_id, session_id, seq — see contract) and Hub Ed25519 signatures on every Hub→node response/message (Hub key fingerprint pinned at join, monotonic backup-safe `hub_seq` with node-reported `last_hub_seq` rollback detection/fast-forward, signed negotiated protocol version). `cryptography` is an **optional extra `federation`**; core and M4 plugin core path stay stdlib-only with lazy import. Absent library ⇒ federation disabled + clear doctor message; Hermes never affected.
5. **Invites** single-use, short-lived, bound to `node_key` (FM-39) and Hub public-key fingerprint; stored hashed at Hub; revocation list; replay protection; `node_key` collision fail-closed (reject enrollment, no merge).
6. **Allowlist empty by default, explicit allow only.** Node reports Kanban/agent **SUMMARY**; task details/comments/events, session lists, conversation history+search, and `session_relations` (delegation graph) are **ON-DEMAND**, paged, redacted at node, budgeted. Hub never stores full-text history (summary snapshots only, bounded TTL). Consumer scopes only narrow, never widen, the node allowlist.
7. Honest partition semantics: unreachable/stale is distinct from stopped worker and from empty; no fabrication.
8. **Fail-open for Hermes:** Hub disconnect/auth failure never blocks or stops Hermes; bounded queue, timeouts, UI/envelope distinguishes unreachable/stale vs stopped vs empty.
9. **Operations:** manual foreground start for initial validation (`hermes fleetwatch hub|node ...` sketch); launchd/systemd user services only later, opt-in, templates deferred.
10. **Compatibility:** existing 18 tools unchanged (compat contract + golden tests); single-collector lock unchanged; FM-39 identity preserved.

### 1.2 Non-goals

- No code, schema files, CLI implementation, service unit, package, or CI job in M5a.
- No SSH transport replacement or SSH key distribution; no Tailscale config/ACL/tag/DNS/cert
  changes in this task; no public ingress or Funnel.
- No remote writes, task/session/Kanban mutation, restart, generic RPC/exec, streaming
  transcripts, telemetry upload, or agent-to-agent/LLM turns.
- No second collector, no second MCP server, no secret issuance/distribution in M5a–c
  (synthetic keys only in tests). No Contabo v1.0.2 compatibility claim until host-verified.

## 2. Architecture

```
 Tailnet (private; network perimeter only, not sole auth)
 Hub: ThinkPad/Omarchy Linux (ONLY Hub)
   FleetWatch Hub core (stdlib; registry, invites, revocations, audit, snapshots)
     - bound 127.0.0.1 when behind Tailscale Serve, or tailnet IP + app TLS in direct mode
     - existing FleetWatch MCP process exposes read-only hub_* tools (consumer scopes) + CLI
     - no inbound path to nodes; sends requests only over node-initiated channels
        ▲ outbound HTTPS: HTTP/1.1 long-poll + POST (node → Hub only)
   ┌────┴──────────────┬──────────────────┬───────────────────────┐
 Mac Node             ThinkPad Node      Contabo Node (v1.0.2)   future Node
 Hermes + plugin      same install unit  standalone stdlib       ...
 bridge (opt-in)      as local node      bridge (default)
```

- **Node bridge:** opt-in local process/entry point speaking the federation protocol and calling
  the same read-only core functions/envelopes as the M4 plugin/CLI. Not a new collector. If not
  enabled, local Hermes plugin/CLI behaves exactly as today. Contabo default = standalone stdlib
  bridge using the same core.
- **Single-collector boundary unchanged (VERIFIED-REPO, M4 `docs/plugin.md`):** one
  `HERMES_HOME` install unit; `collector.lock` scope is the Hermes root/install unit, not the
  physical host. Leader may call the shared snapshot/read path and write only its own
  `plugin-data/hermes-fleetwatch/` cache; follower serves only the leader's cached
  `snapshot.json` (stale marker) or `unreachable` for other direct reads; never fabricates.
  On-demand detail runs through existing read-only core functions and never bypasses the lock
  or adds DB writes. The ThinkPad Hub + Node are separate units: Hub metadata in its own data
  dir; node data via normal collector path.
- **Hub query surface:** `hub_*` handlers on the existing MCP call Hub read-only storage and
  enforce consumer scope (narrowing only). CLI equivalent exists for local/operator use. No new
  MCP server or MCP listener — the `hub_*` tools reuse the existing MCP transport. The Hub's
  federation endpoint (`127.0.0.1:port` behind Serve, or tailnet IP in direct-TLS mode) is a
  separate non-MCP HTTP listener, distinct from MCP and not exposed by the node.

## 3. Identity, enrollment, state machine

- **Node identity = FM-39 fields:** `node_key` (`install_id`), `node_key_scope` =
  `(node_key, home_rel)`, `home_rel`; attributes `hostname`, `version_segment`,
  `hermes_version`, `fleetwatch_version`, `capabilities`. Hub registry key is
  `(node_key, home_rel)` (stable `node_registry_id`); hostname is mutable metadata, never a
  join/identity key. Legacy `node_id` and envelope fields stay byte-compatible; federation
  identity block is additive.
- **Hazards:** missing/malformed `install_id` ⇒ `provisional=true`, excluded from enrollment, no
  minting. Same `node_key` different hostname / copied home ⇒ ambiguous; **collision at
  enrollment is fail-closed**: reject enrollment with `E_NODE_KEY_COLLISION`, no merge, audit
  both; existing node remains untouched. Two homes under one install (`same node_key`,
  distinct `home_rel`) are separate scopes, not a collision. Duplicate concurrent connection
  for one credential never silently replaces; newest is rejected/marked ambiguous and audited.
- **Hub identity:** stable `hub_id` + Hub public-key fingerprint. Invite is bound to the Hub
  fingerprint; node pins it on first enrollment and reports mismatch loudly
  (`E_HUB_FINGERPRINT_MISMATCH`).
- **Auth model (owner decision):** Ed25519 app-layer request signing is the application
  credential. Tailscale tailnet ACL is network perimeter/defense-in-depth, not sole auth.
  **Serve identity headers are NOT used** (VERIFIED-RESEARCH: not populated for tagged devices;
  shared external users can produce headers). `tailscale whois --json` on the Hub host is
  documented audit context only (tagged devices return machine+tags, no user; never `node_key`
  or credential). **HMAC-SHA256** with a per-node secret is documented as **rejected/fallback**
  only: it requires distributing a bearer-equivalent shared secret to the Hub, loses the
  no-secret-at-Hub property, and has weaker non-repudiation; not implemented unless the owner
  later reopens the decision.
- **Crypto packaging:** `cryptography` is an optional extra `federation` (e.g.
  `hermes-fleetwatch[federation]`), imported lazily only on the federation path. Core and M4
  plugin core path stay stdlib-only. If absent: federation disabled, doctor reports
  `E_FEDERATION_DISABLED` with install guidance, Hermes/local tools unaffected. Python stdlib
  has no Ed25519; Ed25519 is not claimed zero-dependency.
- **Invite enrollment (M5b synthetic implementation):** owner creates invite
  (`invite_id`, `token_hash`, TTL 15m, single-use, bound `node_key` + `home_rel` hint, bound
  Hub fingerprint; token printed once, stored hashed, never logged). Owner conveys out of band.
  Node runs `hermes fleetwatch node join` (or standalone equivalent), displays/verifies Hub
  fingerprint, generates Ed25519 keypair locally (private key never leaves node, FleetWatch
  `0600` path, never under `plugin-data`), sends join request over HTTPS with invite token,
  `node_key`, `home_rel`, attributes, public key, proof of possession. Hub validates invite
  hash/TTL/single-use/node_key binding/no collision/Hub fingerprint, applies policy (residual
  owner question: manual approval default) and atomically marks invite used via a single
  compare-and-set (`UPDATE invites SET state='used', used_at=:now WHERE invite_hash=:h AND
  state='open'`; affected rows must be 1, 0 ⇒ `E_INVITE_USED`; no read-then-write); returns
  signed `join_ack` with `credential_id`, `hub_id`, Hub public key/fingerprint, protocol
  limits. Node writes local config/identity
  only; export allowlist remains empty. Revoked/used/invalid invites rejected with coded
  error; all attempts audited metadata-only.
- **Rotation:** per credential `credential_id`, public key, `not_before`, `not_after`,
  `rotated_from`, status. 90-day cadence with 24h overlap; new key signed by old key or owner
  initiated/approved at Hub; old credential becomes `superseded` and stops at overlap end.
  During overlap the node uses the new credential for new polls/requests and drains the old,
  keeping at most one concurrent in-flight poll total across active credentials (contract §6;
  no double-delivery; Hub still enforces ≤1 per credential).
- **Revocation:** Hub list entries `revocation_id`, `target_kind` (credential/node/node_scope),
  `target_id`, `revoked_at`, `reason_code`, `revoked_by`, monotonic `revocation_epoch`.
  Enforced immediately on next request at Hub; node receives coded `E_REVOKED`/auth failure and
  stops auto-retry (5-min auth-failure backoff); revoked state is terminal until new
  invite/re-enrollment. Offline node learns on reconnect; Hub shows revoked marker, never
  silently deletes last-good history without owner action.
- **Node state machine (normative names/transitions in `m5-contract.md`):** `enrolling` →
  `connected` ↔ `stale` → `unreachable`; `enrolling` → `unreachable` after 15min
  join-without-hello timeout; `stale`/`unreachable` → `incompatible` on reconnect `hello` with
  no common version; any → `revoked` or `incompatible`. UI/envelope maps:
  connected = live; stale = `stale` + `last_good_at`/age; unreachable = `unreachable` +
  `last_good_at`/age; revoked = `unknown`/revoked coded reason; incompatible = `unknown`/
  coded protocol reason. `empty` only from a successful zero-row read; stopped worker only from
  positive node evidence. Absence of contact never proves stopped or empty.

## 4. Transport, Tailscale and wire protocol

- **Normative wire format, signing, errors, limits and test list:** `m5-contract.md`.
- **Outbound only:** node initiates TLS to Hub tailnet HTTPS endpoint; Hub never dials a node;
  no SSH key distribution or SSH requirement. FleetWatch opens **no inbound listener** on
  nodes (inspect only the FleetWatch process; `tailscaled` itself may bind local UDP 41641 and
  its local socket — VERIFIED-RESEARCH). Outbound HTTPS/443 and outbound UDP allowed; record
  direct-vs-DERP status (`tailscale ping`/status) as operational telemetry. Tailscale SSH is
  not required and stays out of the M5 policy.
- **HTTP/1.1 long-poll + POST:** long-poll wait 25s, request timeout 10s connect/35s read,
  heartbeat 30s, retries/backoff (provisional values and rationale in contract §6). JSON UTF-8
  messages, bounded sizes, explicit request ids, response timeouts and one-failed-cycle
  tolerance. Through-Serve long-poll behavior is **UNVERIFIED** (no documented timeout/
  buffering; source inspection only): M5d must run a 25s poll-through-Serve acceptance test on
  the deployed Tailscale versions; do not build a security invariant on a fixed proxy timeout.
- **Tailscale Serve / TLS (VERIFIED-RESEARCH with caveats):**
  - Serve terminates HTTPS for `https://<hub>.<tailnet>.ts.net` on 443 and requires HTTPS
    certificates + MagicDNS enabled (admin approval). The Hub's own backend **must bind
    `127.0.0.1`** (Serve reverse proxy supports only `http://127.0.0.1`) and must never expose
    the backend port on the tailnet interface. Direct TLS mode (owner alternative) binds only
    the tailnet IP with app TLS; refuse public bind in both modes.
  - Certificates: Serve automatically provisions a cert for the machine FQDN; **machine name
    and tailnet DNS name are published in public Certificate Transparency logs** — choose a
    non-sensitive Hub machine name and get explicit admin approval for MagicDNS + HTTPS.
    Automatic renewal for Serve certs is **UNVERIFIED** (host check required).
  - Funnel: pages conflict on default state; never treat "off by default" as invariant. M5
    requires explicit verification/denial of the `funnel` node attribute, never running
    `tailscale funnel`, checking both `tailscale serve status` and `tailscale funnel status`
    before/after setup, and remembering that Serve and Funnel cannot share a port (last command
    wins; `funnel` makes it public). Funnel has no identity headers and is unacceptable for the
    Hub.
- **Tailnet policy (owner decision; syntax VERIFIED-RESEARCH):** use grants with `tagOwners`
  and protocol/port in `ip`; legacy ACL `dst: tag:...:443` only if ACLs are used. Canonical M5
  example (must be applied and tested by owner, not in this task):

```json
{
  "tagOwners": {
    "tag:fleetwatch-hub": ["autogroup:admin"],
    "tag:fleetwatch-node": ["autogroup:admin"]
  },
  "grants": [
    { "src": ["tag:fleetwatch-node"], "dst": ["tag:fleetwatch-hub"], "ip": ["tcp:443"] }
  ]
}
```

  **Warning:** Tailscale applies **default allow-all** when the policy file has no `acls`
  section; deny-by-default holds only after the policy/grants exist and are verified. Add
  policy `tests` (allow node→Hub tcp:443; deny other paths/directions) and verify no broad
  allow-all rule remains. Tagged devices have no user identity, Serve headers absent, key
  expiry disabled by default; ephemeral nodes are auto-removed and change IP on recreation
  (conflict with stable `node_key` identity). Auth-key provisioning is out of scope; a tagged
  auth key is a sensitive enrollment secret. Tailnet Lock is optional/out of scope; if enabled
  later, enrollment/signing-node impact is an owner decision.
- **TLS trust:** node verifies Hub certificate/hostname and pins Hub fingerprint (`hub_id` +
  public-key fingerprint; fingerprint defined over the raw Hub Ed25519 public key, learned and
  verified via signed `join_ack`/`hello_ack`); HTTPS only, no plaintext fallback. Application
  Ed25519 signatures authenticate **both directions** end-to-end: node→Hub requests are signed
  by the node credential key, and every Hub→node response/message (`join_ack`, `hello_ack`,
  `heartbeat_ack`, `snapshot_ack`, `request`, `cancel`, `revocation_notice`, errors, idle 204)
  is signed by the Hub Ed25519 key over the canonical string in contract §2, with monotonic
  `hub_seq` replay protection and the negotiated `protocol_version` signed. `hub_seq` is
  persisted backup-safe in reservation blocks of 1,000 (block ceiling written/fsynced before
  use); `hello`/`heartbeat` report `last_hub_seq`, and after a Hub metadata backup restore the
  Hub fast-forwards the persisted counter to `max(reported last_hub_seq, persisted counter) +
  1,000` before issuing any response (contract §2); counters are isolated per
  `(hub_id, node_key)`, so an inflated `last_hub_seq` from one node only advances that node's
  counter and cannot affect or lock out other nodes; nodes never accept a lower `hub_seq`
  (only a signed `hello_ack` with strictly higher `hub_seq` re-trusts). End-to-end auth
  therefore holds even if the transport terminator (Tailscale Serve) misbehaves: it may drop
  or block traffic, but cannot forge or tamper messages or downgrade the negotiated version.

## 5. Policy, allowlist, on-demand boundary

- **Node-local allowlist, default deny.** Explicit federation export config:
  `enabled: false`, `boards.include` literal slugs, `sessions.allow_profiles`, enabled on-demand
  kinds, local budgets/rate limits, optional redaction extra patterns. Empty allowlist exports
  nothing; Hub sees unconfigured/unknown, never healthy `empty`. Hub cannot edit/override node
  config; requests are intersected with local allowlist at the node before any read; denied
  targets use existing no-oracle shape (`E_NOT_FOUND` where existence must not leak).
- **Summary vs on-demand (owner decision):** node periodically reports Kanban/agent **summary
  only** in bounded redacted `snapshot` (≤64 KiB) with per-section envelopes and `read_at`,
  `revision`. ON-DEMAND only (fixed kinds, paged, redacted at node, budgeted): task detail,
  task comments, task events, session list, session messages/conversation history, session
  search, `session_relations` (delegation graph). No bulk conversation sync. Hub stores summary snapshots only,
  bounded TTL 24h; Hub **never stores full-text history** or raw message bodies. Hub-side
  optional response cache is removed/not implemented (avoid ambiguity); on-demand pages are
  proxied and discarded.
- **Consumer scopes:** Hub config maps consumer token (stored hashed) to scope: `nodes`,
  `boards`, `profiles`, `max_detail` (`summary` | `on-demand`), allowed `kinds`, rate limit.
  Effective permission = consumer scope ∩ node allowlist ∩ node-reported data. Consumer scope
  can only narrow, never widen; out-of-scope targets return no-oracle denial. `hub_*` tools are
  read-only, additive to the existing 18 tools, and use the existing envelopes/paging/redaction
  contracts.
- **Read-only by construction:** fixed request kind enum only; no shell/command/path/URL/
  upload/exec kinds; existing core read tiers (`mode=ro`, no migrations) and budgets reused.
  Node never writes Hermes/Kanban state; `state.db`/`kanban.db` opened read-only.
- **Redaction before wire:** all outbound strings pass existing `core.redact`, field
  projection, quoting limits, `home_rel` minimization; secrets (auth files, tokens, env, PEM,
  raw dumps) never read/sent. Node redacts before serialization; no unredacted fallback.
- **Fail-open / bounded resources:** bridge optional separate process; never blocks Hermes
  startup/tools. Bounded in-memory queues (drop oldest/coalesce telemetry), no unbounded disk
  spool, short timeouts, circuit breaker, exponential reconnect backoff 1s doubling to 60s
  cap with full jitter (seeded per node); errors coded locally.
  Hub unreachable/rejecting/5xx leaves local plugin/CLI/Hermes unchanged. Hub bounds inbound
  message sizes, per-node quota/rate, pending queue (≤64, TTL 20s), snapshot size/TTL, disk.

## 6. Data model and storage (conceptual, Hub-side)

- **Node registry:** `node_registry_id`, `node_key`, `home_rel`, `node_key_scope`, attributes
  (`hostname`, `hermes_version`, `fleetwatch_version`, `capabilities`, `protocol_version`),
  `first_seen`, `last_seen`, `last_good_at`, `state`, `ambiguous`, allowlist digest/declared
  policy summary, `status`.
- **Invite:** `invite_id`, `token_hash`, `created_by`, `created_at`, `expires_at`, `state`
  (unused/used/revoked/expired), `used_at`, bound `node_key`/`home_rel`, bound Hub fingerprint,
  `minted_credential_id?`. **Credential:** `credential_id`, node scope, `public_key`, `algo`,
  `created_at`, `not_before`, `not_after?`, `rotated_from?`, `state`
  (active/superseded/revoked), `suspect?` (set only after sustained over-quota `hello` — ≥3
  within rolling 5 min — or ≥3 `hub_seq_rollback_detected` events within rolling 10 min;
  auto-clears after 10 min with no new trigger; owner inspect/rotate/revoke may clear/act
  sooner). **Revocation list:** metadata as §3. **Audit event:** `event_id`,
  `ts`, `actor`, `event` (invite_created/used/join/rotation/revocation/auth_fail/policy_denied/
  session_supersede/hello_rate_limited/hub_seq_rollback_detected),
  node scope, `request_id?`, `code`, `peer_tailnet_hint?`; metadata-only, 30d retention; no
  bodies/tokens/keys/PEM. Hub `hub_seq` counters are kept per `(hub_id, node_key)` in the
  durable Hub store in reservation blocks of 1,000, block ceiling fsynced before use; one
  node's counter is isolated and an inflated report affects only that node (contract §2). **Snapshot store:** per node scope `revision`, `received_at`,
  `read_at`, redacted summary sections, `state`, `last_good_at`; TTL 24h. No full-text/history
  table.
- **Paths (future; owner approves):** Hub data dir e.g. `~/.local/share/fleetwatch-hub/`
  (0700) with `~/.config/fleetwatch-hub/hub.json` (0600); node config e.g.
  `~/.config/hermes-fleetwatch/node.json` (non-secret settings, 0600); node Ed25519 private
  key in a FleetWatch-owned path outside `plugin-data` (e.g.
  `~/.local/share/hermes-fleetwatch/identity/` 0700, key 0600) or OS secret store.
  **Hermes `plugin_data_dir` is explicitly not a secret store** (VERIFIED-RESEARCH); use it
  only for non-secret cache and note profile-scoping if plugin data is used for cache. Hub
  never stores Hermes credentials or raw Kanban/session databases.

## 7. Operations and install flow (future; all UNVERIFIED-HOST)

- **Initial validation = manual foreground start only:** `hermes fleetwatch hub serve
  --foreground` on ThinkPad; `hermes fleetwatch node run --foreground` on Mac/ThinkPad/Contabo
  (or standalone `fleetwatch ...` on Contabo). launchd/systemd user service is later opt-in
  only; service templates are deferred (not in M5a–c).
- **CLI sketch (future, NOT implemented):**

```
# Hub (ThinkPad)
hermes fleetwatch hub init --data-dir ~/.local/share/fleetwatch-hub
hermes fleetwatch hub serve --foreground            # bind 127.0.0.1 behind Serve
hermes fleetwatch invite create --ttl 15m --node-key <install_id> --home <home_rel>
hermes fleetwatch hub revoke --credential <id> | --node-key <install_id> [--reason ...]
hermes fleetwatch hub rotate --node-key <install_id> [--approve]
hermes fleetwatch hub status --json                 # + existing MCP hub_* query surface
# Node (Mac / ThinkPad / Contabo)
hermes fleetwatch setup --role node
hermes fleetwatch node join --hub https://<hub>.<tailnet>.ts.net [--invite-file <path|stdin>]
hermes fleetwatch export allow --board <slug> --profile <profile> [--kind task_detail]
hermes fleetwatch node run --foreground             # optional background only later, opt-in
hermes fleetwatch doctor [--json]                   # includes federation-disabled reason
```

- **Writes and approvals:** `hub init` writes Hub config/data dir only (prints exact paths;
  requires confirmation). `setup`/`node join` read/print effective config, show Hub URL +
  fingerprint, require explicit "yes" before writing node config/identity/pin; send only
  enrollment metadata; do not enable export/service. `invite create` writes Hub registry/audit
  only; token printed once, never logged; `--invite-file` keeps it out of shell history.
  `revoke`/`rotate` require confirmation. Service install (later) prints unit content and writes
  only on explicit request; nothing auto-approved.
- **Owner must approve:** Tailscale admin changes (MagicDNS, HTTPS certs, grants/tagOwners,
  Funnel verification, non-sensitive Hub name), Hub listen/TLS setup, data/config paths, invite
  creation/delivery, node join/fingerprint pin, local export allowlist (empty default),
  detail-kind enablement, consumer scopes, rotation/revocation, service installation.

## 8. Compatibility and Hermes v1.0.2

- **Protocol/versioning rules:** see `m5-contract.md` §7 (additive fields optional, unknown
  fields ignored, unknown type/kind rejected, breaking change requires major + owner approval).
  Existing envelope `schema_version` rules (DESIGN §8) continue.
- **Hermes versions (VERIFIED-RESEARCH):** v1.0.2 exists (released 2026-12-11); on inspected
  plugin surfaces it is **source-compatible** with v0.23.6: `plugin.yaml` manifest schema
  (manifest_version 2, unknown fields warn/ignore), `register(ctx)` methods and
  `plugins/plugin_loader.py` unchanged/additive, `plugin_data_dir`/`plugin_db` unchanged bytes,
  `hermes plugins install` present with hardened security-scan/capability-consent/dependency
  consent flow, `get_default_hermes_root` identical. **Contabo runtime remains UNVERIFIED.**
- **Data schema deltas (VERIFIED-RESEARCH):** sessions schema 34→35 (`sessions.project_id`,
  new indexes; `SCHEMA_VERSION` 35 on v1.0.2 vs 34 on v0.23.6); Kanban `tasks.scheduled_until`
  column + `kanban_db_schedule.py` scheduler in v1.0.2 (absent on v0.23.6). Core readers must
  detect schema at runtime (`PRAGMA table_info`, schema version), never `SELECT *` or assume
  column lists; open `state.db`/`kanban.db` read-only without triggering migration.
- **Contabo default:** standalone stdlib bridge using the same core; v1.0.2 plugin path
  plausible after source review but gated on owner-approved live read-only check. **M5b/M5d
  precondition:** add fixtures for both schemas (sessions 34/35 incl. `project_id`; Kanban
  with/without `scheduled_until`) and verify core readers against them; record actual host
  values before any claim.
- **Plugin install on v1.0.2** may add consent/scan prompts; do not use `--no-deps` to bypass
  dependency handling. If `federation` extra is needed, declare/consent explicitly.

## 9. Failure modes (summary; codes in contract §4)

- **Hub down / unreachable:** node fail-open, bounded queue drops oldest/coalesces, exponential
  reconnect backoff 1s doubling to 60s cap with full jitter (seeded per node); other nodes
  unaffected; no invented data.
- **Auth denied / revoked:** node stops auto-retry (5min auth backoff), local tools unaffected;
  Hub shows revoked marker; no auto re-enroll.
- **Node offline / partition / follower:** Hub shows stale/unreachable + `last_good_at`/age,
  never `empty` or stopped without positive evidence; follower serves only leader cached
  snapshot (`stale`/`E_PARTIAL_NODE`) else `unreachable`, no fabricated rows.
- **Hub backup restore / `hub_seq` rollback:** nodes report `last_hub_seq` in `hello`/`heartbeat`;
  Hub fast-forwards the persisted counter to `max(reported last_hub_seq, persisted counter) +
  1,000` and fsyncs before responding; counters are isolated per `(hub_id, node_key)` (an
  inflated report from one node cannot affect or lock out others); nodes never accept a lower
  `hub_seq` and re-trust only via signed `hello_ack` with strictly higher `hub_seq`; audited
  `hub_seq_rollback_detected`; ≥3 rollback triggers from one credential within rolling 10 min
  set `suspect` (contract §2, tests 3/13).
- **Hello supersede flood / stolen credential:** per-credential `hello` ≤2/min (N=2, checked
  after signature verification) and heartbeat ≤2/min; over-quota ⇒ `E_RATE_LIMITED` (429,
  `retry_after_s`), active session untouched, `hello_rate_limited` audit; `suspect` is set only
  after sustained excess (≥3 rate-limited hellos within rolling 5 min) and auto-clears after
  10 min with no new trigger; over-quota heartbeat is rejected before any fast-forward/fsync;
  node re-hellos on `E_SESSION_UNKNOWN` only with exponential reconnect backoff 1s doubling
  to 60s cap with full jitter (seeded per node) (contract §2 §6, test 14).
- **Malicious Hub request / replay / stolen invite / protocol / clock / oversized:** node
  rejects unknown/out-of-policy with coded error, no shell/path/writes; Hub cannot widen
  policy; nonce/ts/seq/signature/invite checks audited; protocol mismatch ⇒ `incompatible`;
  clock skew/coded error shown as unknown/stale, never invented freshness; size/rate bounded.

## 10. Roadmap, acceptance, test strategy, PR stacking

All phases gated on owner approval; nothing below is started. **PR rules for every phase:**
stacked **Draft** PRs only; never push/merge to `main`; dependency on M4 PR **#34** explicit in
the PR body; base each next phase on the previous phase branch until merged; no code outside
the phase scope; no network/tailnet in CI.

### M5a — Frozen contract (this)
- Deliverables: this design + `m5-contract.md` (message schemas, auth header, error codes,
  state machine, provisional limits, contract test list); report corrections applied; §15
  closed to decisions + residual questions.
- Acceptance: owner decisions encoded; no write/exec verbs; FM-39 preserved; 18-tool/single-
  collector compat stated; all residual unknowns labeled; docs-only, local commit.

### M5b — Node client + Hub core + wire protocol (synthetic loopback; stacked on PR #34)
- Deliverables: Hub registry/invite/credential/revocation store in Hub data dir; node Ed25519
  signing client (lazy optional `cryptography`); join/enrollment; hello/heartbeat/poll/POST;
  replay protection; rotation/revocation APIs; bounded backoff; identity storage 0600; audit
  metadata; doctor message when federation extra absent. **Precondition:** v0.23.6/v1.0.2
  schema fixtures (sessions 34/35, Kanban `scheduled_until`) green.
- Acceptance: contract test list in `m5-contract.md` §9 passes (including hub_seq
  backup-restore rollback recovery and hello-flood/supersede limits; invite single-use/15m/advisory
  binding/hash only; collision fail-closed; replay rejected; rotation overlap 24h; revocation
  immediate at Hub and ≤one poll at node; no node FleetWatch listener; no Hermes writes; outage
  fail-open; synthetic keys only; loopback/fake clocks; golden tests prove 18 tools and single
  collector lock unchanged).

### M5c — Hub query surface via existing MCP + on-demand detail paging (stacked on M5b)
- Deliverables: `hub_*` read-only tools on existing MCP + CLI; consumer token/scopes
  (narrow-only); summary snapshot apply/TTL; on-demand kinds
  (`task_detail`, `task_comments`, `task_events`, `sessions_list`, `session_messages`,
  `session_search`, `session_relations`) with paging/cursors/budgets/cancel; local allowlist
  enforcement/redaction-before-wire; partition/state display; no Hub full-text storage.
- Acceptance: consumer scope never widens node allowlist; denied target no-oracle; summary
  ≤64 KiB; page ≤256 KiB/≤200 items; budgets/truncation/cursor parity with existing tools;
  unavailable node = stale/unreachable+last_good, never empty; stopped-worker distinction; no
  full-text persisted at Hub; malicious-Hub requests rejected with no file/DB/shell access;
  fail-open tests show no blocking/agent turns/LLM calls.
- **M6 reconciliation (multi-host detail fetch):** M5c **absorbs** Hub-routed multi-host detail
  retrieval (task detail/comments/events, session lists/messages/search/relations) with
  paging/redaction/budgets and the single `hub_*` query surface. **M6 retains only** any
  direct/non-Hub multi-host detail fetch for hosts not joined to a Hub (existing DESIGN §3.5
  SSH pull-shim path) reusing the same core readers; M6 must not create a second Hub query
  path, second detail transport, or duplicate `hub_*` tools. If no direct-path requirement
  remains, M6 reduces to direct-fallback documentation/tests and may be deferred.

### M5d / M8 — Pre-install checklist for Mac / ThinkPad / Contabo (checklist only)
- Deliverables: **checklist only** (no install, no service units): host prerequisite checks
  (Python ≥3.11, Tailscale version/status, direct-vs-DERP, MagicDNS/HTTPS/Funnel state,
  non-sensitive Hub FQDN + CT acknowledgment), owner approval gates, read-only HERMES_HOME and
  schema checks (expected sessions 35 and Kanban `scheduled_until` on Contabo v1.0.2), manual
  foreground start/join/verify steps, rollback (remove config/bridge/identity, no Hermes state
  left), outage/revocation drill checklist, residual question answers recorded.
- Acceptance: checklist covers all three hosts with verification labels; no real install or
  credential issuance performed; any real-tailnet tests are owner-run manually, never CI.

### Test strategy (cross-phase)
- **CI synthetic loopback only:** bind `127.0.0.1` ephemeral ports with temp test certs/
  fingerprints or injected transport; fake clocks for TS/nonce/seq/staleness/TTL/backoff;
  fault-injection proxy for disconnect/slow/429/partial frames; no Tailscale binary/daemon/
  tailnet, no real Hermes profile, no network.
- **Safety tests:** AST/static guard no shell/subprocess/exec or DB writes in federation code;
  node opens no FleetWatch listening socket; mutation snapshot proves Hermes/Kanban untouched;
  fail-open tests with Hub unavailable assert no blocking/agent turns/token use and bounded
  queue; logs scanned for invite/keys/bodies.
- **Manual owner verification (not CI):** Tailscale features against docs and real tailnet
  (grants/tests, Serve 25s long-poll through proxy, cert renewal, Funnel status, whois), real
  Mac/ThinkPad/Contabo checks, outage/revocation/partition drills; keep UNVERIFIED labels until
  recorded.

## 11. Closed §15 questions (decisions) and residual owner questions

### 11.1 Decisions (closing the previous 14 open questions)

1. **Hub host/topology:** DECISION — one Hub, ThinkPad/Omarchy Linux primary (alternate allowed), single Hub no HA; data dir default `~/.local/share/fleetwatch-hub/` 0700; disk cap/backup default residual (below). Rationale: owner decision 1; minimal ops.
2. **Tailscale setup/features:** DECISION — Tailscale private network assumed; tagged `tag:fleetwatch-hub`/`tag:fleetwatch-node`; grants syntax with `tagOwners` + `ip: tcp:443`, policy tests, no allow-all default; no SSH keys; no Serve identity headers (unpopulated for tags); `tailscale whois --json` audit only; Serve binds Hub backend `127.0.0.1` (or direct TLS tailnet IP); Funnel denied/never used and explicitly verified; CT publication acknowledged; MagicDNS/HTTPS + non-sensitive name need owner approval.
3. **Transport/dependency:** DECISION — outbound HTTPS HTTP/1.1 long-poll + POST; stdlib core; no WebSocket/HTTP2 in M5; provisional timeouts/sizes in contract §6 pending real-host approval; Serve long-poll UNVERIFIED with acceptance test. Rationale: node outbound-only, minimal install.
4. **Credential scheme:** DECISION — Ed25519 app-layer request signing with `cryptography` as optional extra `federation` (lazy import; absent ⇒ federation disabled/doctor message); Hub Ed25519 signing of all Hub→node responses with Hub key pinned at join and monotonic backup-safe `hub_seq` per `(hub_id, node_key)` (reservation blocks of 1,000; node-reported `last_hub_seq` triggers fast-forward of the persisted counter to `max(reported last_hub_seq, persisted counter) + 1,000` before any response; per-node isolation so one node cannot affect/lock out others; node never accepts lower, re-trusts only via signed `hello_ack` with higher seq; re-enrollment continues counter); session-scoped `seq` with session_id in every request header and fresh session per reconnect; HMAC-SHA256 rejected/fallback only (secret-at-Hub and distribution drawbacks); rotation 90d, 24h overlap (new credential used, at most one concurrent poll total); nonce cache 10m, ±120s window, monotonic seq. Rationale: owner decision 3.
5. **Enrollment policy:** DECISION — invites single-use, 15m TTL, stored hashed, bound to `node_key` + Hub fingerprint; replay protection; collisions fail-closed (reject/no merge); re-enrollment requires new invite; metadata-only audit; manual approval default residual below. Rationale: owner decision 4.
6. **Local allowlist scope:** DECISION — empty default; explicit allow only; snapshot = Kanban/agent summary only; task detail/comments/events, session list/messages/search, `session_relations` (delegation graph) on-demand only; redacted at node; budgets/page caps in contract §6; per-node values set by owner at install (residual below).
7. **Hub persistence/read surface:** DECISION — no full-text history; summary snapshots only ≤24h TTL; audit metadata 30d; no on-demand response cache; read surface = existing MCP `hub_*` tools + CLI; ThinkPad also Node as separate unit. Rationale: owner decisions 1, 5.
8. **Contabo v1.0.2:** DECISION — standalone stdlib bridge default using same core; plugin surfaces source-compatible but host runtime UNVERIFIED; schema fixtures (sessions 34/35, Kanban `scheduled_until`) are M5b/M5d precondition; read-only host checks before any claim; no SSH key distribution. Rationale: owner decision 8 + research.
9. **Background service:** DECISION — manual foreground only for initial validation; launchd/systemd user service later opt-in; templates deferred (not M5a–c); no auto-install. Rationale: owner decision 6.
10. **Revocation/rotation semantics:** DECISION — per-credential/node/node_scope revocation with monotonic epoch; immediate at next Hub request, ≤one poll (25s) at node; node stops auto-retry with 5min auth backoff; revocation push optional/informational only; 90d rotation with 24h overlap; owner notification out-of-band; Hub identity key rotation deferred.
11. **Partition UX:** DECISION — connected/stale (>90s)/unreachable (>180s)/revoked/incompatible via contract state machine; always `last_good_at`/age; never empty/stopped without evidence; alerts/notifications not in M5.
12. **Version support matrix:** DECISION — protocol major/minor negotiation via `hello.protocol_versions:[min,max]` and single signed `hello_ack.protocol_version` (no downgrade below node min); no common ⇒ `E_PROTOCOL_UNSUPPORTED`; additive-only within v1; breaking requires major + owner approval; Hermes v0.23.6 vs v1.0.2 rows in §8; Contabo runtime UNVERIFIED until host check.
13. **Fetch-to-Hermes path:** DECISION — one common read-only `hub_*` surface on existing FleetWatch MCP (plus CLI), consumer token/scopes narrow-only to nodes/boards/profiles and summary/detail; per-consumer gates preserved and intersected with node allowlist. Rationale: owner decisions 1, 5.
14. **Fail-open budgets:** DECISION — provisional values in contract §6: queue ≤64 pending requests/TTL 20s, snapshot ≤64 KiB, page ≤256 KiB/≤200 items, poll 25s, heartbeat 30s, exponential reconnect backoff 1s doubling to 60s cap with full jitter (seeded per node), auth backoff 5min, rate 30/min/consumer, per-credential hello/supersede ≤2/min (N=2; checked after auth) and heartbeat ≤2/min (sustained hello/rollback excess sets credential `suspect`, auto-cleared after 10 min without new trigger), max nodes 16; validated in synthetic loopback with fake clocks; real-host values need owner approval at install. Rationale: owner decision 7.

### 11.2 Residual owner questions (essential only; each has a recommended default)

1. **R1 — Tailscale admin changes:** approve MagicDNS + HTTPS certs, canonical grants/`tagOwners` + policy tests, Funnel verification, non-sensitive Hub name. *Default: approve all; Serve on 127.0.0.1; `tailscale funnel status` empty; no Funnel.*
2. **R2 — Hub backup/disk cap:** exact data dir, disk cap, backup retention. *Default: `~/.local/share/fleetwatch-hub/`, 512 MiB cap, daily metadata backup 7 days; Hub store includes backup-safe `hub_seq` counters (reservation blocks + node-reported rollback fast-forward, contract §2), so a restore self-heals without re-enrollment.*
3. **R3 — Initial allowlists/scopes:** which boards/profiles each node exports and which consumers see which nodes/boards/profiles (summary vs detail). *Default: empty export until owner names them; one consumer per Hermes profile, summary-only.*
4. **R4 — Join approval policy:** auto-accept valid bound invite vs manual per-join approval. *Default: manual approval at Hub for M5d/first install; revisit after validation.*
5. **R5 — Real-host validation window:** approve read-only Contabo v1.0.2 checks (schema 35, Tailscale/DERP, Python/`cryptography`) and the 25s Serve long-poll test. *Default: run M5d/M8 checklist, no writes/installs, record results first.*

## 12. NOT approved / not started

- **No implementation:** no code, schema files, CLI commands, protocol library, service units,
  tests, or CI jobs were added or started for M5.
- **No real connection / credentials:** no Hub process, no real enroll/invite issuance, no keys
  or secrets generated or distributed; synthetic keys only in future tests.
- **No network/transport changes:** no Tailscale command, tailnet join, ACL/grant/tag/DNS/cert/
  Serve/Funnel changes, no SSH keys distributed.
- **No real-host install:** no Mac/ThinkPad/Contabo configuration or Hermes profile/state
  touched; no agent runs or LLM tokens spent.
- **Contabo v1.0.2 and untested hosts remain UNVERIFIED** until owner-approved read-only host
  checks in M5d; no compatibility claim before recorded results.
- **Owner approval required before any M5 phase or action**, including residual questions in
  §11.2.
