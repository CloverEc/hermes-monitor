# M5 — FleetWatch Hub / Tailscale Federation Design

**Status:** DESIGN PROPOSAL ONLY — NOT APPROVED, NOT STARTED. No implementation, no network,
no Tailscale configuration, no Hub deployment. See "NOT approved / not started" at the end.

**Date:** 2026-12-18 (JST)
**Branch:** `docs/m5-hub-design` (worktree `branches/m5d`)
**Base:** `origin/main` `3518cae0643fa192dbbe58132fdd462bb0f5825f`
**Scope:** docs-only design for a multi-host FleetWatch federation: ThinkPad/Omarchy Linux as
the Hub candidate, Mac and Contabo Linux as nodes, Tailscale private connectivity with HTTPS inside the tailnet,
node-initiated outbound connections, invitation enrollment, and read-only/on-demand data exchange that preserves
FleetWatch's existing envelope and identity contracts.

## 0. Verification legend and evidence

- **VERIFIED-REPO (docs/source in this repo):** read from `docs/`, `README.md`, `../../DESIGN.md` (workspace file, not
  tracked in this worktree), and `docs/plugin.md` on branch `feature/fm4-native-plugin` (worktree `../fm4`). No live
  Hermes profile, real credential, tailnet, or remote host was accessed.
- **UNVERIFIED-TAILSCALE:** every statement below about Tailscale features (Serve, WhoIs, ACLs, certificates, DNS,
  DERP/relay, `tailscale status`, `tailscale up`, etc.) is **unverified**. No Tailscale official documentation URL was
  fetched in this task (no network). Each such claim must be checked against the official Tailscale docs before M5b,
  and the design must not depend on any unverified behavior as a security invariant.
- **UNVERIFIED-HOST:** no host procedure below was executed. Mac local host details come only from existing repo/M4
  verification notes (`docs/plugin.md` labels Hermes 0.23.6 on this Mac as VERIFIED-BY-SOURCE / TESTED locally for
  some plugin behaviors). ThinkPad Linux, Omarchy, Linux CI, and Contabo are **UNVERIFIED**.
- **UNVERIFIED-CONTABO:** Contabo runs Hermes **v1.0.2**; its plugin API, CLI subcommands, configuration shape, and
  database schema are **UNVERIFIED** and must be tested read-only before any M5 install path there is claimed to work.
- **VERIFIED-REPO identity/boundary facts used below:**
  - `node_key` = `install_id` (32 lower-hex, per Hermes install root), with `node_key_scope={node_key, home_rel}`,
    `home_rel`, `version_segment`, `durable`, `provisional`, `ambiguous`; legacy `node_id` string is transitional and
    byte-preserved (DESIGN §3.1, FM-39 docs). Missing `install_id` is provisional and never joins. Same `node_key`
    with different hostnames is `ambiguous` and never merged.
  - Envelope states are `ok|stale|unreachable|empty|unknown`; `empty` requires a successful zero-row read and `code:
    null`; unavailable data is never presented as an empty list (DESIGN §3.2, §3.3).
  - M4 plugin: read-only, 18 tools, default-deny homes/boards/profiles, single collector per `HERMES_HOME` install
    unit via `collector.lock`; leader collects and writes `snapshot.json` under
    `<HERMES_HOME>/plugin-data/hermes-fleetwatch/`; follower returns only the leader's cached snapshot
    (`stale`/`E_PARTIAL_NODE`) and `unreachable` for all other tools; no service unit in M4; future optional
    standalone Collector user service is explicitly out of M4 scope (`docs/plugin.md` on `feature/fm4-native-plugin`).
  - Existing federation transport design is SSH pull shim + optional HTTPS snapshot endpoint (DESIGN §3.5); M5
    proposes replacing the default multi-host transport with node-outbound HTTPS-to-Hub, keeping SSH
    optional/undecided and never mandatory.
  - Session/history reads enforce allowlists, redaction before slicing, per-chunk caps, byte budgets, keyset cursors,
    and coded errors (`DESIGN` §5.9, FM-44 rules in `docs/config.md`). On-demand transport must reuse these exact
    functions/envelopes.

## 1. Goals and non-goals

### 1.1 Goals

1. One owner-operated **Hub** (ThinkPad running Linux/Omarchy is the candidate) aggregates read-only FleetWatch status
   from the Mac, the ThinkPad itself, Contabo, and future nodes.
2. **Nodes only make outbound connections** to the Hub over private Tailscale connectivity with HTTPS inside the
   tailnet. No inbound public ports on any node; no mandatory SSH key distribution; no SSH listener change required.
3. **Invitation-based enrollment** with per-node identity bound to FM-39 `node_key` and `node_key_scope`; preserve
   board/profile identity across hosts (`node_key` + `home_rel` + board slug + profile).
4. Per-node **local allowlist, default deny**: the node is the policy decision point for what leaves the host. The Hub
   cannot widen it, even if the Hub is compromised or misconfigured.
5. Honest partition semantics: unreachable network, stopped worker, and empty result are distinct; stale markers carry
   age/last-good; no data is fabricated or shown as empty.
6. Detailed session/history is fetched **on demand only** through request/response with request ids, budgets, paging,
   timeouts, and existing FleetWatch redaction/envelopes. No bulk conversation sync by default.
7. Read-only by construction: no arbitrary command execution, no shell, no writes to Hermes/Kanban state; Hub requests
   are a fixed, schema-validated allowlist of read kinds.
8. **Fail-open for Hermes**: Hub down, disconnected, slow, or misbehaving must never block Hermes startup/turns, spawn
   agent turns, spend LLM tokens, or corrupt local tools.
9. Minimal install procedures and a future `hermes fleetwatch setup` / `join` UX covering Mac, ThinkPad (Hub),
   Contabo, and future Linux hosts, with explicit user approvals and clear "what is written where".
10. Credential/identity lifecycle: version/capability negotiation, authentication, rotation, and revocation with a
    revocation list and audit trail.

### 1.2 Non-goals

- No code, schema, CLI implementation, service unit, package, or CI job in this task.
- No SSH transport replacement in M5a; SSH remains as documented in DESIGN §3.5 and is not required for this design.
  No SSH key distribution is introduced.
- No Tailscale configuration changes, ACL edits, tailnet enrollment, device tags, or real Hub deployment in this task;
  no communications/outreach started.
- No remote writes, task mutation, session mutation, Kanban writes, restart commands, or generic RPC/exec endpoint
  over the federation channel.
- No streaming live transcripts, telemetry upload, LLM inference, or agent-to-agent turns.
- No public ingress, no Funnel unless separately approved and verified (and default deny).
- No second collector implementation; M5 uses the existing core/plugin collector boundary.
- No Contabo v1.0.2 compatibility claim until verified on that host.

## 2. Architecture overview (candidate)

```
 Tailnet (private; HTTPS inside tailnet)                         [TAILSCALE-UNVERIFIED]
 ┌──────────────────────────── Hub: ThinkPad/Linux/Omarchy ───────────────────────────┐
 │  FleetWatch Hub service (stdlib core, read-only aggregation, registry, audit)       │
 │  - listens only on tailnet interface behind tailnet HTTPS termination               │
 │  - stores metadata: node registry, invites, credentials, revocations, last-good     │
 │  - no inbound path to nodes; sends requests only over node-initiated channels       │
 └───────────────▲─────────────────────────────▲─────────────────────────────▲─────────┘
                 │ outbound HTTPS/WSS/HTTP poll │                             │
                 │ (node → Hub only)             │                             │
        ┌────────┴────────┐          ┌──────────┴──────────┐        ┌─────────┴─────────┐
        │ Mac node        │          │ ThinkPad node(opt.) │        │ Contabo node      │
        │ Hermes + plugin │          │ local core/plugin   │        │ Hermes v1.0.2     │
        │ FleetWatch      │          │ (same install unit) │        │ UNVERIFIED API    │
        │ bridge (opt-in) │          │                     │        │ stdlib bridge     │
        └─────────────────┘          └─────────────────────┘        └───────────────────┘
```

- A **node-side bridge** is an opt-in local process/entry point that speaks the federation protocol and calls the same
  read-only core functions/envelopes as the M4 plugin/CLI. It is not a new collector and holds no privileged channel.
  If it is not installed/enabled, the local Hermes plugin/CLI behaves exactly as today.
- **Single-collector boundary (VERIFIED-REPO, `docs/plugin.md`):** one `HERMES_HOME` is one install unit;
  `collector.lock` scope is the Hermes root/install unit, not the physical host. The bridge must not start a second
  collector or bypass the lock:
  - Leader: may call the shared snapshot/read path and write only its own `plugin-data/hermes-fleetwatch/` cache as
    the plugin already does.
  - Follower: serves only the leader's cached `snapshot.json` (stale marker), `unreachable` for other direct reads,
    exactly as the plugin does; never fabricates.
  - Future standalone Collector user service (out of M4) may become the dedicated leader; the bridge then behaves as
    follower/peer and must respect the same lock and paths.
  - On-demand session/board detail executes through existing read-only core functions with existing
    allowlists/redaction/budgets; it never bypasses the lock or adds DB writes.
- The ThinkPad can be both Hub and a local node install, but those are separate units: Hub metadata lives in its own
  data dir; node data comes from `HERMES_HOME` via the normal collector path. If co-located, still use
  tailnet/loopback-safe transport and the same local allowlist rules.

## 3. Identity model (preserves FM-39)

- **Node identity = FM-39 fields:** `node_key` (`install_id`), `node_key_scope` = `(node_key, home_rel)`, `home_rel`,
  plus non-identity attributes `hostname`, `version_segment`, `hermes_version`, `fleetwatch_version`, `capabilities`.
- The Hub registry key is `(node_key, home_rel)` (or a stable `node_registry_id` assigned by Hub derived from those).
  Hostname is mutable metadata and never a join/identity key.
- Legacy `node_id` strings and all envelope fields stay byte-compatible; M5a adds a federation identity block
  additively in the bridge/registry, not by rewriting core tools.
- **Preservation across hosts:** rows keep `(node_key, node_key_scope, board_slug, profile)`; same profile name on two
  hosts renders as `profile@node` (host attribute, never merged). Boards remain keyed by node scope, not profile
  alone.
- **Hazards carried forward:**
  - Missing/malformed `install_id`: `provisional=true`, excluded from federation enrollment unless the owner
    explicitly accepts a provisional local-only label; no minting.
  - Copied home / cloned install (same `node_key`, different hostname): mark every member `ambiguous=true`; Hub
    refuses silent merge and flags both entries; revoked or ambiguous nodes require explicit owner action. Duplicate
    concurrent connections for one credential do not silently replace each other; newest join must be rejected or
    marked ambiguous and audited.
  - Two homes under one install (`same node_key`, distinct `home_rel`): separate node scopes, not a collision.
- **Hub identity:** Hub has a stable `hub_id` and TLS/public-key fingerprint shown in invites/join output; node pins
  it on first enrollment and reports mismatch loudly.

## 4. Transport and connectivity

### 4.1 Connectivity assumptions

- **UNVERIFIED-TAILSCALE:** Tailscale is assumed to provide private tailnet connectivity and HTTPS addressing inside
  the tailnet. All of the following require official-doc verification before M5b: `tailscale up`, ACL/tag enforcement,
  MagicDNS naming, `tailscale serve` HTTPS/identity behavior, certificate issuance/renewal, `tailscale whois`,
  relay/DERP behavior, firewall/interface binding behavior.
- No public bind anywhere. Hub must refuse to start if configured listen address is not tailnet/loopback-only
  (mirroring the existing MCP refuse-start rule). Nodes open no listening socket for federation.
- Node outbound only: node initiates TLS connection to Hub's tailnet HTTPS endpoint. Hub never dials a node, never
  requires SSH, never uses SSH keys for federation.
- Tailscale is network perimeter/defense-in-depth, **not** the only authentication factor (see §5). If tailnet ACLs
  are misconfigured, per-node credentials still gate the Hub application API, and Hub cannot force nodes to export
  beyond local allowlists.

### 4.2 Transport mechanism comparison (outbound only)

| Option | Bidirectionality with node-outbound only | Stdlib/minimal-install fit | Operational notes | Verdict |
|---|---|---|---|---|
| HTTPS long-poll (HTTP/1.1) + POST ingest | Node POSTs `/poll` (held ≤25s) to receive Hub requests, POSTs events/responses separately | **Best**: stdlib `http.server`/`ssl`/`urllib`/`http.client`, no pip on nodes | Poll cycle every ≤25s; requests delivered immediately while poll pending; proxy/firewall friendly; easy timeouts/backoff; no new dependency | **Recommended baseline** for M5a/M5b |
| WebSocket (`wss`) | True full-duplex over one outbound connection | Needs third-party lib or hand-rolled RFC6455; conflicts with core stdlib-only guard unless optional extra | Best latency/overhead, framing/ping/pong; proxy/tailnet support must be verified | Deferred; revisit if owner allows optional dependency |
| HTTP/2 long-poll | Multiplexed requests over HTTP/2 | Needs `h2`/`hyper`-class dependency or complex implementation | Head-of-line avoided; TLS/ALPN/proxy complexity; overkill for minutes-scale telemetry | Not selected |
| SSE downlink + POST uplink | Long-lived outbound GET stream + outbound POSTs | Stdlib feasible; simple text framing | One-way stream; responses still POST; reconnect/event-id bookkeeping; proxy buffering must be verified | Acceptable fallback; more moving parts than poll+POST |

**Recommendation:** HTTPS (TLS) **HTTP/1.1 long-poll downlink + POST uplink** from node to
Hub, JSON messages, bounded sizes, explicit request ids, heartbeats and timeouts. This keeps nodes dependency-free
(Python ≥3.11 stdlib), works with an outbound-only posture, and is testable on synthetic loopback without Tailscale.
Re-evaluate WebSocket only via an owner decision; do not add it silently. TLS trust: use Hub certificate verified by
node against pinned tailnet hostname/fingerprint; `[TAILSCALE-UNVERIFIED]` certificate/HTTPS termination choice
(Tailscale Serve vs owner-managed reverse proxy/private CA) is an open question.

## 5. Authentication, enrollment, rotation, revocation

### 5.1 Auth options compared

| Option | How it works | Pros | Cons / risks | Verdict |
|---|---|---|---|---|
| mTLS over tailnet | Hub issues per-node client cert; node connects with client cert; Hub verifies chain/revocation | Strong channel binding; no bearer in headers | Cert issuance/renewal/CRL/clock/serial management; node key storage; private CA operational burden; Tailscale transport TLS may terminate before app (must verify end-to-end/termination) | Possible hardened profile later; not baseline |
| Tailscale tailnet identity (`whois`/Serve headers) | Hub identifies node by source tailnet IP/identity or identity headers; ACL restricts who can reach Hub | No app secret distribution; device lifecycle via tailnet | Coupled to tailnet admin/ACL correctness; feature behavior/header trust must be verified; identity is device/user not necessarily `node_key`; shared host/device nuances; harder to represent per-node credential rotation/revocation independent of tailnet | Use as **network/secondary factor only**, not sole auth |
| Bearer token / invite token as credential | Per-node random token in header | Simplest | Replay if logged/leaked; rotation/revocation needs storage; token theft impersonates node; typo/leak into env/logs; invite token must not double as long-lived credential | Use **invite token only for enrollment**, not as long-lived auth |
| **Per-node public-key credential (Ed25519) + challenge-response over tailnet HTTPS** | Node generates keypair locally at join; Hub stores public key; each connection/request signs Hub nonce + request metadata; Hub verifies and checks revocation | Private key never leaves node; no bearer secret replay (nonce/sequence/timestamp); per-credential rotation/revocation; stdlib-friendly (signing may require owner-approved crypto dependency or vendored implementation — open question); independent of tailnet identity | Key storage/file permissions; replay/clock handling; crypto implementation must be vetted; Hub compromise can still request only local-allowlisted reads | **Recommended application credential** combined with tailnet ACL boundary |

**Recommended auth model:** Tailnet ACL denies everything except node→Hub HTTPS service
(`[TAILSCALE-UNVERIFIED]`) **plus** per-node Ed25519 credential established by invitation, with challenge-response on
the connection and per-request binding (credential_id, request_id, body hash, timestamp/nonce/sequence). Invite tokens
are single-use enrollment secrets, stored hashed on Hub, never logged. If owner rejects a crypto dependency/algorithm,
fallback is HMAC/bearer over verified TLS with rotation/revocation; decision is open.

### 5.2 Invitation enrollment flow

1. Owner (or authorized Hub admin) creates invite bound optionally to expected `node_key` (preferred: operator knows
   `install_id` read-only from node) with TTL (e.g. ≤15 min, configurable), single-use, and an allowed-home/role hint.
   Hub stores only hash of invite token; prints token once to owner, never logs it.
2. Owner delivers invite out of band (copy/type), not via public channels.
3. Node runs future join command (`hermes fleetwatch join ...` or standalone equivalent): verifies Hub
   identity/fingerprint shown to user, generates node keypair locally, collects `node_key`, `home_rel`, attributes,
   sends `join` over HTTPS with invite token + public key + signed proof of possession.
4. Hub validates tailnet path/ACL assumptions, invite hash/TTL/use, `node_key` binding (if set) and `ambiguous`
   checks; records credential; may require explicit owner approval on Hub (open question: auto-accept vs manual
   approve). Returns `credential_id`, `hub_id`, protocol limits; marks invite used atomically.
5. Node writes only its own config/identity files (mode 0600), does not write Hermes state. Local export allowlist
   stays empty by default; no telemetry flows until owner explicitly configures it.
6. Stolen invite protections: single-use, short TTL, tailnet ACL gating, optional pre-bound `node_key`, Hub approval
   option, audit log; revoke unused invite.

### 5.3 Credential rotation

- Each credential has `credential_id`, public key, `not_before`, optional `not_after`, `rotated_from`, status. Node
  can request rotation over authenticated channel (new public key signed by old key), or owner can initiate/approve on
  Hub; overlap window (e.g. configurable short window) allows switch without losing connectivity; old credential
  becomes `superseded` and stops authenticating at window end. Private key generated locally; never exported. Hub
  never sends keys. TTL/rotation cadence open for owner.

### 5.4 Revocation

- Hub revocation list entries: `revocation_id`, `credential_id` or `node_key` scope, `revoked_at`, `reason`,
  `revoked_by`, monotonic `revocation_epoch`. Revocation is checked on every connection/request (cached with short TTL
  bounded by epoch). Node receives `E_AUTH_DENIED`/revoked coded error and stops auto-retrying; local logs record
  coded outcome. Revocation can target one credential, one node_key scope, or all credentials of a node; revive
  requires new invite/re-enrollment. Owner/CLI audit trail stores metadata only, no secrets/bodies.
  Offline/partitioned node cannot be told instantly; Hub rejects when it reconnects, and owner can remove node from
  display/keep stale marker.

## 6. Local policy and read-only boundary

- **Node-local allowlist, default deny.** Node config has an explicit federation export section (not yet implemented):
  `enabled: false` by default; `boards.include` literal slugs; `sessions.allow_profiles`; optional detail kinds;
  optional per-request budgets. Empty allowlist means export nothing (Hub sees state `unknown`/unconfigured, never
  empty healthy). This mirrors M4 plugin default-deny. Hub registry cannot edit/override node config; Hub requests are
  intersected with local allowlist at the node before any read, and denials return the same `E_NOT_FOUND`/denied shape
  as existing profile gates (no existence oracle).
- **Redaction before wire.** All outbound strings pass existing `core.redact` (built-ins plus local patterns),
  enum/field projection, quoting limits, and `home_rel` path minimization; secrets (auth files, tokens, env, PEM, raw
  transcript dumps) are never read or sent. Node redacts before serialization; Hub is untrusted with secrets, so no
  unredacted fallback.
- **Read-only by construction.** Fixed request kind enum only (e.g. snapshot summary, session
  list/messages/search/relations, board/tasks/detail/comments/events per existing contracts); no
  shell/command/path/URL/file upload kinds. Existing core read tiers (`mode=ro`, WAL rules, no migrations) and
  budgets/caps are reused. Hub never triggers writes to Hermes/Kanban; node does not accept write/action verbs in
  schema. No arbitrary command execution, no PTY, no SSH fallback in the federation protocol.
- **Fail-open / bounded resources:** bridge is an optional separate process (or lazily spawned tool path only if
  explicitly enabled) that must not block Hermes startup or tool calls. Queues are in-memory bounded (configurable
  small cap) with drop-oldest/coalesce for telemetry; no unbounded disk spool; no agent turns; no LLM calls; no
  credential reads from Hermes. Network calls have short timeouts and circuit breaker; errors stay local and coded. If
  Hub is unreachable/5xx/rejecting, local plugin/CLI and Hermes behave normally (fail-open), and retries use bounded
  exponential backoff + jitter (e.g. base to cap 15m aligned with DESIGN §3.3 `E_TRANSPORT_REFUSED`; exact defaults
  open).
- **Hub availability:** Hub stores registry metadata + last-good summaries; on-demand responses are not bulk-persisted
  by default (open question whether any bounded cache is allowed). Hub must bound inbound message sizes, request
  rates, per-node quotas, and disk.

## 7. Partition and state semantics

- Keep the existing envelope vocabulary: `ok`, `stale`, `unreachable`, `empty`, `unknown`, with one `code` + reason
  for non-ok/empty. `empty` only after successful zero-row read.
- **Network partition ≠ stopped worker ≠ empty list:**
  - Disconnected node: Hub shows node `unreachable`/`stale` with `last_good_at`, `age_s`, `reason_code` (e.g.
    transport/auth/timeout); keeps last-good snapshot marked stale; worker rows are not relabeled `stopped`.
  - Worker stopped only from positive node evidence per existing rules (§5.9/status docs); absence of contact never
    proves stopped.
  - On-demand request while disconnected: explicit unreachable/stale/budget error, never an empty items page or cached
    fabrication.
- **Snapshot/delta atomicity:** Hub applies deltas only when `base_revision` matches its stored revision;
  mismatch/parse failure/gap ⇒ discard delta, keep last-good (stale), wait for full snapshot; never merge partial
  sections as `ok`.
- **Clock/age:** use Hub receive time and node `read_at`; where skew is detected mark unknown/stale rather than
  fabricate freshness; expose both where relevant.
- **Hub outage:** local Hermes unaffected; bridge exits/backs off without blocking; when Hub returns,
  re-authenticates, resumes heartbeat/snapshot; queued summaries bounded and stale-marked, dropped items not presented
  as current.

## 8. Protocol sketch (v1, JSON over HTTPS)

### 8.1 Framing and common rules

- JSON UTF-8 object per message, max message bytes enforced both sides (default bounded; exact cap open); unknown
  fields ignored for forward compatibility, unknown `type`/`kind` rejected with coded error. `schema_version` and
  `protocol_version` echoed.
- Every request has unique `request_id` (UUID/opaque id, never reused per connection/session), `kind`, bounded
  `params`, `budget_bytes`, `deadline_s`, optional `cursor`/paging args. Responses echo `request_id` and include a
  FleetWatch envelope plus paging/truncation/ redaction markers; out-of-order/duplicate ids are rejected/deduplicated.
- Authentication binding: each message/request carries credential proof `(credential_id, nonce/sequence, timestamp,
  signature over canonical method/path/body hash)`; Hub checks freshness/replay cache and revocation. Exact crypto
  library/algorithm selection is an open owner decision.
- Error shape: `{code, reason, retryable}` with existing `E_*` codes where applicable plus federation codes
  (`E_AUTH_DENIED`, `E_INVITE_INVALID`, `E_INVITE_EXPIRED`, `E_REVOKED`, `E_REPLAY`, `E_PROTOCOL_UNSUPPORTED`,
  `E_VERSION_UNSUPPORTED`, `E_BUDGET_EXCEEDED`, `E_RATE_LIMITED`, `E_REQUEST_UNKNOWN`, `E_REQUEST_EXPIRED`,
  `E_ALLOWLIST_DENIED` (or existing shape where no-oracle requires E_NOT_FOUND), `E_POLICY_UNAVAILABLE`). Error text
  never includes tokens/keys/bodies/paths.

### 8.2 Message types

| Message | Direction | Purpose / required fields |
|---|---|---|
| `hello` / `hello_ack` | node→Hub (after Hub challenge or challenge included in poll response) → Hub→node | Protocol/capability negotiation, identity (`node_key`, `node_key_scope`, `home_rel`, attributes), `hub_id`/pinning, auth challenge-response, limits, chosen protocol. Hub marks node connecting/connected only after auth + invite/credential checks. |
| `heartbeat` / `heartbeat_ack` | node→Hub → Hub→node (or ack on next poll) | Liveness and sequence progression; minimal payload (state summary optional); Hub records `last_seen`; timeout marks node unreachable/stale. Node backs off on repeated failure. |
| `snapshot` | node→Hub | Full bounded, redacted FleetWatch summary (allowlist-filtered, no history bodies), `revision`, `read_at`, per-section envelopes. Sent initially and on revision change/full refresh. |
| `snapshot_delta` | node→Hub | `base_revision`→`revision` changed/removed section map; only applied on matching base; bounded; no session message bodies. Hub may request full snapshot on mismatch. |
| `snapshot_ack` | Hub→node | Confirms stored revision (or requests full snapshot) so node can drop old state; does not acknowledge data as valid beyond freshness rules. |
| `request` | Hub→node | On-demand read: `request_id`, `kind` (fixed enum: sessions list/messages/search/relations, board/tasks/detail/comments/events, status metadata), logical targets (board slug/profile/session/task id), paging cursor, `budget_bytes`, `deadline_s`. No shell/path/URL/exec. Node checks local allowlist/auth/rate limits before any read. |
| `response` | node→Hub | Echo `request_id`, `state`, FleetWatch envelope, `next_cursor`/`has_more`, truncation/redaction markers, bytes used; denied/unavailable uses coded envelope (no-oracle where required). Expired requests answered with `E_REQUEST_EXPIRED` or dropped per idempotency rule. |
| `cancel` | Hub→node | Cancels an in-flight request by id; node stops bounded work; late response dropped by request-id window. |
| `revocation_notice` | Hub→node (on active connection) | Optional push of revocation epoch/credential status; node must not rely on it for security (Hub enforces at auth); logged coded. |

On-demand requests execute only existing read-only core functions; budgets are clamped to node local maxima (Hub may
request lower, never higher), matching `sessions.response_budget_bytes` and 64 KiB envelope soft budget / 256 KiB hard
ceiling from `docs/config.md`. Continued content paging uses existing continuation fields
(`content_offset`/`content_limit`/ `content_token`) and `E_CONTENT_STALE`/`E_CONTENT_BUDGET_TRUNCATED` semantics where
the underlying tool supports them.

## 9. Data model (Hub-side metadata, conceptual)

| Entity | Key fields | Notes |
|---|---|---|
| Node registry | `node_registry_id`, `node_key`, `home_rel`, `node_key_scope`, `hostname` (attr), `hermes_version` (attr), `fleetwatch_version`, `capabilities`, `protocol_version`, `first_seen`, `last_seen`, `last_good_at`, `state`, `ambiguous`, `allowlist_digest`/declared policy summary, `status` | Keyed by install identity, never hostname; stores metadata + last-good summaries only; limits per-node row/size. |
| Invite | `invite_id`, `token_hash`, `created_by`, `created_at`, `expires_at`, `state` (unused/used/revoked/expired), `used_at`, `bound_node_key?`, `bound_home_rel?`, `minted_credential_id?` | Single-use, TTL, hashed token, never logged/echoed after creation. |
| Credential | `credential_id`, `node_registry_id`/`node_key`, `public_key`, `algo`, `created_at`, `not_before`, `not_after?`, `rotated_from?`, `state` (active/superseded/revoked) | One or more active during rotation overlap; private key node-local only. |
| Revocation list | `revocation_id`, `target_kind` (credential/node/node_scope), `target_id`, `revoked_at`, `reason_code`, `revoked_by`, `revocation_epoch` | Monotonic epoch; checked per auth/request; metadata only. |
| Audit event | `event_id`, `ts`, `actor`, `event` (invite_created/used/join/rotation/revocation/auth_fail/policy_denied), `node_key`/scope, `request_id?`, `code`, `peer_tailnet_hint?` | No bodies/tokens/keys/PEM; bounded retention; redaction-safe. |
| Snapshot store | per node scope: `revision`, `received_at`, `read_at`, redacted snapshot sections/delta base, `state`, `last_good_at` | Last-good only; stale markers computed on read; no history transcript store by default. |
| On-demand response cache | optional (default off): `request_id`, `expires_at`, metadata only or capped redacted page | Open question; no bulk persistence, no unbounded cache. |

Storage: Hub local SQLite/JSON under owner-chosen data dir (e.g. `~/.local/share/fleetwatch-hub/`, mode 0700; exact
path open), backup/retention limits open. Hub does not store Hermes credentials or raw Kanban/session databases.

## 10. Versioning and compatibility matrix rules

- Protocol version SemVer-like integer major/minor (`protocol_version`); FleetWatch package version separate; Hermes
  version is an attribute only. `hello` advertises `min/max_protocol`, capabilities, and `schema_version`; negotiation
  picks highest mutual supported major/minor; no common version ⇒ coded `E_PROTOCOL_UNSUPPORTED`, no downgrade guess.
  Hub never pushes/executes code; node never auto-updates.
- Backward compatibility rules: additive fields optional; unknown fields ignored; unknown capability flags not
  assumed; unknown request `kind` rejected; enum extension must be capability-gated. Breaking change requires new
  protocol major and explicit owner approval; existing envelope `schema_version` rules (DESIGN §8) continue to apply.
- Compatibility matrix (must be filled with test results before claims):
  - FleetWatch node bridge versions: latest tested + N-1 minor (policy open); older rejected with clear coded reason,
    not silently degraded.
  - Hub versions: supports documented range; mixed-version matrix tests in CI synthetic.
  - Hermes versions: M4 plugin API verified only against local Hermes 0.23.6 source (`docs/plugin.md`
    VERIFIED-BY-SOURCE); **Contabo Hermes v1.0.2 API is UNVERIFIED**. M5 node bridge therefore must be usable via
    stdlib core/CLI path independent of Hermes plugin API where possible; plugin integration on v1.0.2 requires
    separate verification.
  - Hosts: Mac verified only as far as existing repo docs; ThinkPad/Omarchy Linux Hub, Contabo Linux, and any Linux
    node are **UNVERIFIED** until owner-approved host tests.
- Capability negotiation examples: `snapshot_delta`, `on_demand_sessions`, `continuation`, `board_detail`,
  `redaction_patterns_version`; only offer/enable if implemented and locally allowlisted. Hub displays capability
  mismatch as `unknown`/ coded reason, never as empty.

## 11. Failure modes

| Failure | Detection | Node local behavior | Hub display / safety | Recovery |
|---|---|---|---|---|
| Hub down / unreachable | connect/TLS/poll timeout, coded error | Fail-open; Hermes unaffected; bounded queue drops oldest; exponential backoff+jitter (cap open, design default 15m) | Other nodes remain; no node data invented | Auto-reconnect; re-auth; resume snapshot |
| Node offline / network partition | heartbeat timeout at Hub; node poll failures | Local collection/tools continue; no blocking | Node `unreachable`/`stale` + last_good_at/age; never `empty`; workers not `stopped` | Reconnect; stale markers clear only on fresh evidence |
| Node gateway down (collector) | existing envelopes/gateway verdicts | Existing tier rules/`unreachable` codes | Reflected as gateway/node stale, not hub fault | Gateway returns; state honest |
| Collector follower (lock held elsewhere) | lock check | Serves only leader snapshot (stale/E_PARTIAL_NODE), other reads unreachable (`docs/plugin.md`) | Shows stale/reason, no fabricated rows | Leader writes snapshot; bridge becomes leader only if lock free |
| Auth denied / revoked | HTTP 401/403 coded E_AUTH_DENIED/E_REVOKED | Stop auto retry; owner-action flag; keep local library working | Node shows auth/revoked marker; no auto re-enroll | Owner rotates/re-enrolls/revokes appropriately |
| Stolen invite / replay attempt | Hub invite validation; nonce/timestamp/signature/request-id checks | Legit node unaffected; attacker cannot reuse used invite or replay old signed message | Audit event; invalid invite rejected; ambiguous duplicates flagged | Revoke invite/credential; re-enroll legit node |
| Malicious Hub request | Node schema/auth/allowlist validation | Reject unknown kind/out-of-allowlist; no shell/path/writes; rate/budget denials; local audit | Hub cannot widen local policy; denial coded | Owner disconnects/revokes Hub pin; node still local-only |
| Malformed / oversized message | size/JSON/schema validation | Drop/close connection with coded reason; no partial parse application | Coded node error; no state corruption | Next clean hello/poll |
| Protocol/version mismatch | hello negotiation | Refuse with E_PROTOCOL_UNSUPPORTED; local unaffected | Node marked incompatible reason | Upgrade node/bridge with owner approval |
| Duplicate `node_key` / clone | registry + hello collision check | Second connection rejected/flagged; no silent merge | `ambiguous=true` on members; audit | Owner resolves (revoke one/re-enroll/rename scope) |
| Clock skew | timestamp freshness check fails | Treated as replay/auth error or unknown freshness; detailed diagnostics coded | Stale/unknown rather than invented age | Fix clocks; reconnect |
| Hub storage full/corrupt | write/read errors | No node impact | Hub degrades/fails closed for registry writes; local tools unaffected | Operator repairs; re-sync snapshots |
| Rate limit / budget exceeded | counters/bytes | Respond E_RATE_LIMITED/E_BUDGET_EXCEEDED; bounded work stops | Coded status, page pagination retained | Backoff, smaller page/retry |
| Tailnet unavailable | TLS/connect/DNS failure (`[TAILSCALE-UNVERIFIED]`) | Same as Hub down; fail-open/backoff | Unreachable/stale; no empty fabrication | Tailnet recovers; reconnect |

## 12. Install procedures (minimal, future; all UNVERIFIED-HOST)

Principles: default-deny; no auto-start/auto-enroll; no SSH key distribution; no writes to Hermes state; explicit
approval for files written and tailnet/service changes; commands shown below are future UX sketches, not existing
commands.

### 12.1 Mac node (candidate)

1. Ensure Tailscale is installed/joined to the owner tailnet (owner does this separately; `[TAILSCALE-UNVERIFIED]`).
2. Install FleetWatch core/plugin via existing M4 procedure if using Hermes plugin (`docs/plugin.md` on
   `feature/fm4-native-plugin`; e.g. install disabled then enable). Local tools work without federation.
3. Configure local FleetWatch allowlists (homes/boards/sessions) as today; federation export allowlist remains empty
   by default.
4. Obtain invite from Hub owner; run future `hermes fleetwatch join --hub <tailnet-https-url> --invite <token>`;
   review displayed Hub fingerprint; approve identity/config writes.
5. Set local export allowlist explicitly (boards/profiles, detail kinds/budgets); approve enabling bridge. Run bridge
   manually or opt into future launchd user service only with explicit approval. No inbound port/listener is opened.

### 12.2 ThinkPad Linux/Omarchy Hub (candidate, UNVERIFIED-HOST)

1. Install Tailscale and join tailnet; verify tailnet ACL/interface binding per official docs
   (`[TAILSCALE-UNVERIFIED]`).
2. Install FleetWatch Hub runtime (stdlib Python ≥3.11 core; no Hermes plugin required for pure Hub role). Enable
   tailnet HTTPS termination/reverse proxy per owner decision (`tailscale serve` or private-cert proxy;
   `[TAILSCALE-UNVERIFIED]`).
3. Initialize Hub data dir/config (future `hermes fleetwatch hub init` or standalone CLI), mode 0700 config/keys, bind
   only tailnet/loopback address; refuse public bind.
4. Create invite (`hermes fleetwatch invite create --ttl ... [--node-key ...] [--home ...]`), deliver out of band;
   token printed once/not logged.
5. Start Hub (manual or explicit opt-in systemd user unit); verify doctor/self-check without network beyond tailnet;
   no inbound path to nodes.
6. If ThinkPad is also a node, configure its local node separately under normal collector lock scope.

### 12.3 Contabo Linux node — Hermes v1.0.2 (UNVERIFIED-CONTABO)

1. **Do not assume** Hermes v1.0.2 has the M4 plugin API, `hermes fleetwatch` subcommands, or verified schema; all are
   UNVERIFIED. First perform owner-approved read-only checks of Python version, Hermes version, HERMES_HOME layout,
   install_id, and plugin availability; record results before enabling.
2. Prefer standalone stdlib FleetWatch core/bridge path (Python ≥3.11, read-only HERMES_HOME access) that does not
   import Hermes SDK/plugin APIs; if plugin path is later verified on v1.0.2, use existing M4 install procedure only
   after explicit approval.
3. Join tailnet (`[TAILSCALE-UNVERIFIED]`), configure local allowlists default-deny, enroll with invite via standalone
   `fleetwatch join` equivalent, enable bridge opt-in (manual or systemd user unit only after approval). No SSH keys
   distributed, no inbound port, no Hermes writes, no agent/LLM activity triggered.

### 12.4 Future `hermes fleetwatch setup` / `join` UX (CLI sketch)

```
# Hub (ThinkPad) — future, NOT implemented
hermes fleetwatch hub init --data-dir ~/.local/share/fleetwatch-hub \
  --listen <tailnet-address> --tls <config-ref>
hermes fleetwatch hub serve            # refuses non-tailnet/public bind
hermes fleetwatch invite create --ttl 15m [--node-key <install_id>] [--home <home_rel>]
hermes fleetwatch hub revoke --credential <id> | --node-key <install_id> [--reason ...]
hermes fleetwatch hub rotate --node-key <install_id> [--approve]

# Node (Mac / ThinkPad / Contabo) — future, NOT implemented
hermes fleetwatch setup --role node            # interactive; writes local config only
hermes fleetwatch join --hub https://<tailnet-host>:<port> --invite <token>
hermes fleetwatch export allow --board <slug> --profile <profile> [--detail sessions:list]
hermes fleetwatch bridge run                   # opt-in background/manual foreground
# standalone equivalent where Hermes CLI/API is absent (e.g. Contabo v1.0.2 UNVERIFIED):
fleetwatch join --hub ... --invite ... --home <HERMES_HOME>
```

**Flows / what is written where / approvals (all future):**

- `setup`: reads/prints effective config; with explicit confirmation writes node config (e.g.
  `~/.config/hermes-fleetwatch/node.json`, non-secret settings) and does not touch `~/.hermes`; asks before any
  network enablement. Node identity private key written to FleetWatch-owned path under
  `<HERMES_HOME>/plugin-data/hermes-fleetwatch/` (plugin unit) or `~/.config/hermes-fleetwatch/identity/`/XDG data
  path (standalone), mode 0600, owner-only; never printed/logged/committed. Exact paths open to owner.
- `join`: shows Hub URL + fingerprint, requires explicit "yes" to write identity/credential and record Hub pin; sends
  only enrollment metadata (`node_key`, scope, attributes, public key, invite proof); prints credential id; does not
  enable export or start service.
- `invite create` / `revoke` / `rotate`: writes Hub registry/audit only; prints token once (invite), never logs it;
  requires explicit confirmation for revocation/rotation.
- Service install (`--install-service` or separate command) only if explicitly requested: prints/show exact
  launchd/systemd unit content and writes only after approval; no automatic service installation (consistent with M4's
  no-service stance).
- User must approve: tailnet joining/ACL changes (separate from FleetWatch), Hub listen and TLS setup, data/config
  paths, invite creation/delivery, node join/fingerprint pin, local export allowlist (empty by default), detail-kind
  enablement, rotation/revocation, service installation. Nothing is auto-approved by default.

## 13. Threat model (STRIDE-lite)

| Threat | Scenario | Mitigations / assumptions / residual risk |
|---|---|---|
| Spoofed node | Attacker claims another node's public `node_key`/hostname | `node_key` is identifier not secret; Ed25519 challenge-response credential required; duplicate-node-key collision flagged `ambiguous`, no silent merge; tailnet ACL limits reachability (`[TAILSCALE-UNVERIFIED]`); audit auth failures. Residual: compromised node private key = that node identity until revoked. |
| Stolen invite | Invite token leaked/copied from chat/log/screen | Single-use, short TTL, hashed at Hub, optional pre-bound `node_key`/home, optional manual Hub approval, enrollment over tailnet HTTPS, audit; invite grants no read access before owner-configured allowlist; never logged. Residual: invite stolen + used before legit node within TTL if bound not used; mitigate by binding + short TTL + approval. |
| Replay | Attacker re-sends signed hello/request/response or old snapshot/delta | Nonce/challenge per connection, timestamp freshness + replay cache, monotonic sequence, request_id uniqueness, body hash in signature, base_revision check for deltas; TLS protects channel; reject stale messages. Residual: clock-skew window, bounded replay cache memory; document limits. |
| Compromised node | Node host/process attacker controls node | Blast radius limited by that node's local allowlist + redaction-before-wire; Hub cannot widen policy; no inbound on other nodes; node cannot command Hub/other nodes; revoke credential/node scope; tailnet ACL isolate (`[TAILSCALE-UNVERIFIED]`); local Hermes unaffected. Residual: attacker already has node's local data; Hub last-good/stale evidence could be withheld by malicious node (display as stale/untrusted, not stopped/empty). |
| Malicious Hub | Hub or its operator compromised / over-curious | Node enforces local allowlist/schema/read-only kinds/budgets; no arbitrary commands/paths; refuses width expansion; redaction before send; node pins Hub identity; owner can disconnect/revoke Hub; Node logs denials; Hub sees only explicitly exported redacted data. Residual: Hub can omit/lie about what it displays to owner; node-side policy is the containment boundary, not Hub honesty. |
| Tailnet ACL assumptions | Misconfigured ACL, tagged device, control-plane compromise, shared tailnet user | Tailnet is defense-in-depth, not sole auth; Hub refuses public bind; app credentials + allowlists + read-only limits remain; assume tailnet ACLs deny-by-default and nodes expose no inbound service (`[TAILSCALE-UNVERIFIED]` needs official-doc verification before relying on Serve/WhoIs/headers). Residual: tailnet-level compromise can DoS/attempt enumeration; auth and policy still gate application data; monitor auth failures. |
| Log/secret leakage | Tokens/keys/bodies/paths in logs, errors, crash dumps, audit, wire | Invite tokens stored hashed/printed once; private keys node-local 0600 never logged; redaction before wire and structured log scrubbing; no auth.json/.env/PEM reads; `home_rel` path minimization; audit metadata only; size-bounded logs; logs do not echo raw envelopes by default. Residual: operator debug dumps/verbose mode; local disk compromise; document retention. |
| Traffic inspection / MITM on tailnet | Wrong Hub endpoint, cert/hostname spoofing, proxy | HTTPS-only; node verifies Hub certificate/fingerprint and pins `hub_id`; no plaintext fallback; TLS termination choice verified against official docs (`[TAILSCALE-UNVERIFIED]`); application signatures provide end-to-end auth even if transport terminator misbehaves. Residual: compromised Hub endpoint by design can request allowed reads. |
| DoS / resource exhaustion | Flood requests/connections/messages; queue memory; DB disk full | Bounded message/body sizes, per-node rate/budget, bounded queue/drop-oldest, timeouts/circuit breaker, disk caps, fail-open local; Hub backpressure coded; node rejects oversized/malformed early. Residual: network-level DoS on Hub host/tailnet. |
| Supply chain / update | Rogue update/code push via Hub | No Hub code push/update/exec; node never auto-updates; installs remain explicit operator actions with existing release verification; Hub protocol is data-only. | 

## 14. Phased roadmap and acceptance criteria

All phases are gated on explicit owner approval; nothing below is started.

### M5a — Contract freeze and safety baseline (docs + schemas only)

- Deliverables: owner-approved decisions for §15; wire schema definitions for messages and error codes
  (docs/schema-only); threat model checklist; config key spec for federation (`federation.enabled=false`, hub URL,
  identity paths, local export allowlist, budgets, backoff) default-deny; version/capability negotiation contract;
  synthetic test plan.
- Acceptance: owner signs off open questions; contract review confirms no write/exec verbs, no second collector, FM-39
  identity fields preserved, all tailnet claims marked UNVERIFIED; no code/network/Tailscale changes.

### M5b — Enrollment, credentials, registry (node + Hub skeleton, synthetic only)

- Deliverables: Hub registry/invite/credential/revocation store (Hub data dir only); future `join`/invite lifecycle;
  challenge-response auth, replay protection, rotation and revocation APIs; node outbound HTTPS client with bounded
  backoff; local identity storage (0600); audit log metadata.
- Acceptance tests: single-use expiring invite; duplicate use rejected; replay old signature/ request rejected;
  rotation overlap works and old credential stops; revocation immediate at next request and node stops auto-retry; no
  node inbound listener; no Hermes writes; mocked Hub outage leaves local collector/plugin behavior unchanged and
  queues bounded; credentials/invites never appear in logs/errors; synthetic loopback tests only.

### M5c — Data plane: snapshot/delta, on-demand requests, partition semantics

- Deliverables: snapshot + delta send/apply with revision mismatch fallback; heartbeat/ stale markers; fixed-kind
  request/response with request ids, budgets, paging, cancellation, existing continuation fields; local allowlist
  enforcement/default-deny/redaction-before-wire; Hub read-only aggregation view preserving `node_key`/board/profile
  identity and envelope states.
- Acceptance tests: unavailable node renders unreachable/stale with last-good age, never empty; stopped-worker
  distinction preserved; on-demand denied profile/board returns no-oracle denial; budget clamp/truncation/pagination
  matches existing contracts; redaction straddling-boundary parity; delta mismatch leaves last-good stale and never
  partial ok; malicious-Hub-style out-of-policy/unknown-kind requests rejected with no file/DB/shell access; fail-open
  tests assert no agent turns/LLM calls/blocking; synthetic loopback only.

### M5d — Packaging, setup/join UX, host verification and operator drills

- Deliverables: install procedures for Mac, ThinkPad Hub, Contabo; future `hermes fleetwatch
  setup`/`join`/`invite`/`revoke` UX implemented behind explicit approvals; opt-in launchd/systemd user service (no
  auto-install); doctor/diagnostics; docs updates; owner verification checklist for real tailnet behavior.
- Acceptance criteria: dry-run/setup prints every file write and requires approval; default config exports nothing; no
  SSH key distribution required; no public ports; Contabo v1.0.2 read-only compatibility verified and recorded
  (otherwise remains UNVERIFIED and not claimed); real-tailnet tests executed manually by owner, not in CI; outage
  drill (stop Hub, disconnect node, revoke node) shows correct stale/unreachable semantics and local Hermes
  unaffected; rollback = disable/remove config/bridge, no Hermes state left.

### Test strategy (cross-phase)

- **CI synthetic loopback only:** bind `127.0.0.1` ephemeral ports with temporary test CA/certs/fingerprints or
  injected transport; fake clock for staleness/auth freshness; fault-injection proxy for disconnect/slow/429/partial
  frames; two-node/one-Hub Python fixtures; no real Tailscale binary/daemon/tailnet, no real Hermes profile, no
  network.
- **Contract tests:** JSON schema validation both directions; unknown field compatibility;
  malformed/oversized/replay/duplicate id; error-code vocabulary; identity/FM-39 preservation; no-oracle denial
  parity; redaction parity with existing core tests.
- **Safety tests:** static/AST guards no shell/subprocess/exec or DB writes in federation code; node opens no
  listening socket (inspect sockets during loopback test); mutation snapshot proves Hermes/Kanban untouched; fail-open
  tests with Hub unavailable assert no blocking/agent turns/token use and bounded queue drops; logs scanned for
  invite/keys/bodies.
- **Manual owner verification (not CI):** Tailscale feature verification against official docs and real tailnet
  (Serve/ACL/WhoIs/DNS/cert), real Mac/ThinkPad/Contabo installs, outage/revocation/partition drills; record results
  and keep UNVERIFIED labels until then.

## 15. Open questions for the owner

All items are **`[OPEN]`** — no defaults below are approved except where stated as proposal.

1. `[OPEN]` Hub host and topology: confirm ThinkPad/Omarchy Linux as Hub; single Hub only (no HA) for M5; Hub data dir
   path, disk cap, backup/retention.
2. `[OPEN]` Tailscale setup and features: which tailnet/ACL policy/tags, who administers it, whether Hub uses
   Tailscale Serve/HTTPS or owner-managed reverse proxy/private cert, whether `whois`/identity headers are trusted as
   secondary factor. All Tailscale feature behavior must be verified against official docs before M5b; no config
   changes in this task.
3. `[OPEN]` Transport/dependency choice: approve recommended HTTPS HTTP/1.1 long-poll+POST stdlib baseline, or allow
   optional WebSocket/HTTP2 dependency; exact message/body size caps and timeouts.
4. `[OPEN]` Credential scheme: approve Ed25519 app-layer public-key credentials with challenge-response (and chosen
   stdlib/crypto implementation or dependency policy), or choose mTLS/bearer fallback; rotation cadence and overlap
   window.
5. `[OPEN]` Enrollment policy: invite TTL, single-use binding to `node_key`/home, whether Hub requires manual owner
   approval for every join, who may mint invites, re-enrollment process after wipe/revocation, duplicate/clone
   handling confirmation.
6. `[OPEN]` Local allowlist scope per node: which boards/profiles export summaries; whether session/agent metadata is
   in snapshot vs on-demand; which on-demand kinds are enabled per node; local redaction extra patterns; budgets/rate
   limits.
7. `[OPEN]` Hub persistence: confirm no bulk conversation/history storage by default; whether any bounded on-demand
   response cache/audit retention is allowed; owner-facing Hub read surface (CLI/JSON/MCP/plugin) and whether Hub
   itself is a FleetWatch node.
8. `[OPEN]` Contabo v1.0.2: approve read-only compatibility verification plan in M5d; which install path (standalone
   stdlib bridge vs plugin) is acceptable; Hermes/Python/OS details; no SSH key distribution remains required.
9. `[OPEN]` Background service: opt-in user service (launchd/systemd) vs manual `bridge run`; auto-start policy and
   approval wording; exact service unit ownership/rollback.
10. `[OPEN]` Revocation/rotation semantics: per-credential vs per-node revocation, whether revocation pushes to nodes,
    owner notification expectations; Hub identity key rotation.
11. `[OPEN]` Partition UX: exact stale/unreachable display labels, max stale age, whether alerts/notifications exist
    (not in M5 design), behavior for ambiguous/collision state.
12. `[OPEN]` Version support matrix: FleetWatch minimum/N-1 support window, protocol versioning/deprecation policy,
    Hermes version compatibility matrix wording (v1.0.2 remains UNVERIFIED).
13. `[OPEN]` Fetch-to-Hermes path: does the Mac Hermes plugin consume Hub data via the same node protocol as a client
    (Hub acts as source), or a separate read-only Hub query surface? How are per-consumer board/profile gates
    preserved?
14. `[OPEN]` Fail-open budgets: default outbound queue cap, drop policy, reconnect backoff cap, max request
    concurrency/timeout per node.

## 16. NOT approved / not started

- **No implementation:** no code, schema files, CLI commands, protocol library, service units, tests, or CI jobs were
  added or started for M5.
- **No communications started:** no outreach, PR, push, issue, chat message, or Tailscale vendor contact; local commit
  only for this design document.
- **No Tailscale configuration changes:** no `tailscale` command run, no tailnet join/ACL/ Serve/tag/DNS/certificate
  changes, no assertion that Tailscale behavior is verified.
- **No Hub deployed:** no Hub process/service installed or started, no data dir/registry/ invite/credential/revocation
  record created, no real host (ThinkPad, Mac, Contabo) reconfigured.
- **No real Hermes touched:** no Hermes profile/config/state read or written beyond repo docs; no SSH keys distributed
  or generated; no agent runs or LLM tokens spent.
- **Contabo v1.0.2 and all untested hosts remain UNVERIFIED:** no claim of compatibility or successful install until
  owner-approved host verification in M5d.
- **Owner approval required before any M5 phase or action**, including the open questions in §15.
