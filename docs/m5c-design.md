# M5c — Hub query surface through the existing FleetWatch MCP

Status: design + slice 1 implementation (stacked on `feature/m5b-node-hub-core`).
Normative references: the M5a frozen wire contract v1.0 and M5 Hub design documents on
the `docs/m5-hub-design` branch (worktree `branches/m5d`; design; non-normative where it
differs from the contract). Everything in this slice is synthetic-loopback only: no real
hosts, no real credentials, no Hermes/gateway/Tailscale/Telegram MCP access, no
`auth.json`/`.env` reads.

## 1. Goal and boundaries

One FleetWatch MCP server remains the **single entry point**. The Hub answers reads for
remotely joined nodes by fetching data **on demand** from the node over the frozen v1.0
node→Hub protocol (Hub never dials a node; the node long-polls). The Hub stores no bulk
conversation history and no response cache: on-demand pages are proxied and discarded.

In scope for M5c overall:

- multi-host Kanban boards/tasks, agents, task detail, session history/search/continuation
  paging through the existing MCP tools (additive optional parameters only);
- per-consumer token + scopes (narrow-only), intersected with the node's local allowlist
  and the node-reported data;
- redaction before the wire, path/home minimisation, bounded pages and budgets, paging and
  opaque continuation tokens;
- honest node/partition state: `stale`, `unreachable`, `empty`, `worker-stopped` are
  distinct; unavailable data is never reported as `empty`;
- credential revocation, connection loss/reconnect, no-oracle denials, all verified in a
  synthetic loopback + isolated local-TLS test environment with synthetic credentials only.

Out of scope / unchanged: the 18-tool inventory and every existing parameter/default;
the plugin and core stay stdlib-only; federation stays an optional extra; no real-host
install or service unit is created by this branch.

## 2. MCP surface decision (flagged for owner)

The M5a design sketched a `hub_*` read-only tool family additive to the existing 18 tools.
The M5c owner scope tightens this: the existing FleetWatch MCP stays the single entry
point and the 18-tool inventory must remain intact unless a change is justified and
approved. We therefore implement Hub routing **inside the existing tools**:

| Tool | Additive optional parameter | Hub wire kind |
| --- | --- | --- |
| `fleet_task_detail` | `node_key` | `task_detail` |
| `fleet_task_comments` | `node_key`, `cursor` | `task_comments` |
| `fleet_task_events` | `node_key`, `cursor` | `task_events` |
| `fleet_sessions` | `node_key` | `sessions_list` |
| `fleet_session_messages` | `node_key` | `session_messages` |
| `fleet_session_search` | `node_key` | `session_search` |
| `fleet_session_relations` | `node_key` | `session_relations` |
| `fleet_boards` | `node_key` | `boards_list` (v1.1) |
| `fleet_tasks` | `node_key` | `tasks_list` (v1.1) |
| `fleet_agents` | `node_key` | `agents_list` (v1.1) |
| `fleet_workers` | `node_key` | `workers_list` (v1.1) |

The original M5c design only covered the seven v1.0 kinds; adopting contract v1.1
(§3 Q2/Q3) expanded on-demand routing to the four listing kinds above. Semantics: when
`node_key` is omitted (or empty) the tool behaves **exactly** as before (local read,
default path). When `node_key` is supplied and Hub query is enabled the call is routed
to that joined node over the Hub. When `node_key` is supplied but Hub query is not
configured/enabled, the call returns a coded `E_FEDERATION_DISABLED` envelope and
never falls back to a local read.

This keeps `TOOL_NAMES` at 18 (golden test `assert len(TOOL_NAMES) == 18` untouched) and
only adds optional properties to eleven published `inputSchema` documents and matching
Python keyword arguments (`signature_drift` and byte-equality descriptor tests stay
honest). This is a deliberate deviation from M5a's `hub_*` naming; see open question Q1.

## 3. Frozen-contract gaps (open questions for owner)

1. **No list kinds.** `REQUEST_KINDS` v1.0 is exactly
   `task_detail`, `task_comments`, `task_events`, `sessions_list`, `session_messages`,
   `session_search`, `session_relations`. There is no `boards_list`, `tasks_list`,
   `agents_list`, or `workers_list` request kind, so multi-host boards/tasks/agents
   cannot be fetched on demand under v1.0. The M5a design covered them via periodic
   bounded summary `snapshot` sections (`kanban`, `agents`), which the contract allows
   (summary only, ≤64 KiB, 24 h TTL). Slice 1 implements all seven v1.0 kinds. Slice 2
   must either (a) use summary snapshots for boards/tasks/agents, or (b) obtain a REVIEW
   pass and contract v1.1 bump adding list kinds. We will not silently extend the enum.
2. **No `worker-stopped` response state.** v1.0 `RESPONSE_STATES` is
   `ok|stale|unreachable|empty|unknown`. The existing FleetWatch envelope vocabulary is
   likewise closed. Worker-stopped is therefore displayed as separate **positive
   evidence** (explicit metadata in the node's answer / summary, e.g. a stopped worker
   row) carried alongside a legal envelope state, never inferred from silence. Slice 1
   proves stale/unreachable/empty and "unavailable is never empty"; the worker-stopped
   rendering lands with the workers/summary slice once the positive-evidence field is
   agreed.
3. **MCP discovery of joined nodes.** With no new tool, node discovery will be an
   additive `hub` block in `fleet_info` (enabled flag, scoped nodes/status/last_good_at;
   never secrets). Slice 1 wires the provider hook and default-off behavior; the
   `fleet_info` block lands in slice 2 so `fleet_info`'s existing output stays byte-stable
   for default installs.

## 4. Architecture (slice 1 modules)

```
MCP client ── existing tool (+ optional node_key/cursor)
                │
                ▼
        mcp_server/tools.py  ──(node_key set)──► HubQueryProvider.query(tool, node_key, args)
                                                     │  (federation/query.py: HubQueryClient)
                                                     ▼
                                           HubCore (consumer scope ∩ allowlist)
                                             enqueue signed request → 127.0.0.1 Hub
                                                     ▲ long-poll (node→Hub only)
                                                     │
                                           NodeClient (NodeAllowlist default-deny)
                                                     ▼
                                           NodeReadApi.handle(kind, params, page)
                                                     ▼
                                     existing core readers / MCP document builders
                                     (kanban_ro, SessionsApi; redaction, budgets)
```

- **`federation/query.py::NodeReadApi`** — node-side read API handlers. It accepts only
  the seven frozen request kinds and kind-specific params (unknown extra params are
  ignored for forward compatibility; missing/wrong-typed params return a coded
  `E_SCHEMA_MISMATCH` envelope). Each handler reuses the existing documented tool
  builders (`kanban_task_*_document`, `sessions_list_document`, …) over the node's
  single explicit `HERMES_HOME` `Config`, so redaction, field projection, 64 KiB guards
  and budgets are the same ones local tools use. Before returning it:
  - normalises states/codes to the federation vocabulary, mapping local scope/absence
    errors (`E_FORBIDDEN`, `E_NOT_FOUND`, `E_KANBAN_SCOPE_AMBIGUOUS`, …) to a single
    canonical `state="unknown", code="E_NOT_FOUND", reason="not found"` (no-oracle);
  - strips local absolute paths (`path`, `home`, `db_path`, home prefix in strings) and
    never includes `source` on the wire;
  - lifts paging metadata (`next_cursor` or numeric `next_offset` from the existing
    builders) to the response top level so the node client can preserve opaque cursors.
- **`federation/node.py` (small additive fix)** — when a `request_handler` returns
  top-level `next_cursor`/`has_more`/`truncated`, `NodeClient` honours those values
  instead of re-slicing a `rows`/`items` list. Handlers that return a bare list or the
  legacy `{"state","value"}` shape keep the old automatic offset paging untouched.
- **`federation/query.py::HubQueryClient`** — Hub-side on-demand fetch client:
  - maps tool call → wire `kind` + `params` + `page` (`cursor`, `limit` ≤200);
  - encodes/decodes opaque HMAC-bound continuation tokens
    `fwq1.<b64url(payload)>.<mac>` where the payload is bound to
    `(node_key, kind, sha256(canonical params))` and authenticated with the consumer
    token; tampered or cross-node/cross-kind/cross-param tokens are rejected as
    `E_SCHEMA_MISMATCH` before any request is enqueued. Node cursors never leave the
    Hub in clear text;
  - calls `hub.consumer_request` (consumer scope check: node/board/profile/kinds/
    `max_detail`, narrow-only) and waits for the response via injectable `pump` +
    timeout, returning a coded envelope on timeout;
  - composes the final state with `hub.node_status`: a node that is `stale` or
    `unreachable` yields `stale`/`unreachable` + `last_good_at`, **never** `empty`, even
    if a stale cached page says `empty`; `revoked`/`incompatible` map to `unknown` with
    the coded reason; `empty` is only passed through from a successful zero-row node
    answer while the node is connected;
  - normalises consumer/node scope denials and missing targets to one identical
    no-oracle envelope (`unknown`, `E_NOT_FOUND`, `"not found"`);
  - returns the existing §3.2 envelope shape plus additive fields: `node_key` at top
    level and inside `value`, `source="hub/<node_key>"`, `has_more`, `next_cursor`
    (opaque continuation token), so board/profile/node identity survives across hosts;
  - bounds the page in bytes (256 KiB hard cap; node already enforces its budget).
- **MCP wiring (`mcp_server/server.py`, `tools.py`)** — `build_server(..., hub_query=None)`
  accepts an optional provider object (duck-typed: `query(tool, node_key, args)`). Default
  `None`. The seven tools pass `node_key`/`cursor` through a shared routing helper:
  - `node_key is None` → existing local implementation, zero behavior change;
  - `node_key` set, provider `None` → `E_FEDERATION_DISABLED` coded envelope;
  - `node_key` set, provider present → `provider.query(...)` and a defensive redaction
    pass at the MCP boundary (same boundary as local results).
  The provider is constructed outside `mcp_server` (lazy import of `federation`), so the
  base/core/MCP jobs without `cryptography` never import federation; default-off imports
  stay identical (verified by `tests/test_federation_disabled.py`).

## 5. Required properties → verification

| Property | How verified (synthetic only) |
| --- | --- |
| Authentication | Hub Core rejects unsigned/bad-signature requests (`test_federation_contract`); `HubQueryClient` requires a registered consumer token; unknown/wrong consumer token returns a coded refusal. Synthetic Ed25519 seeds only. |
| Access restriction | 3 layers: consumer scope (node/board/profile/kinds/max_detail) in `HubCore.consumer_request`; node `NodeAllowlist` default-deny; node core config `boards.include`/`sessions.allow_profiles`. Tests assert consumer scope never widens node allowlist. |
| Credential revocation | Hub `revoke_credential`/`revoke_node` → next fetch returns `E_REVOKED`-coded `unknown` envelope, never data; node poll learns revocation and stops. |
| Redaction | Synthetic secret in task title/body/message (`sk-...`, `password=...`) never appears in Hub-visible envelope; path/home fields stripped. |
| Paging / continuation | Multi-page session/task comment reads: page 2 uses Hub token; tampered token, token from another node/kind/params rejected; node cursor not exposed. |
| No-oracle | Missing board/profile/task/session and denied board/profile/task/session produce byte-identical canonical envelopes (`E_NOT_FOUND`/`"not found"`); unknown node and out-of-scope node likewise. |
| Connection loss / reconnect | Fake transport raises `E_TRANSPORT_REFUSED` during poll; with clock advanced the fetch returns `unreachable`/`stale` + `last_good_at`; after transport recovers and node polls again, a new fetch returns `ok`. |
| States | `empty` only from successful zero-row node read; clock advanced past stale/unreachable thresholds overrides to `stale`/`unreachable`; a node answer arriving while Hub thinks node stale never yields `empty`. Worker-stopped positive-evidence rendering: slice 2 (see §3 Q2). |
| Identity | Every hub-routed envelope carries `node_key` (top-level + value) and `source="hub/<node_key>"`; same board/profile slug on two nodes stays distinguishable by `node_key`. |
| Backward compatibility | `len(TOOL_NAMES) == 18`, descriptor/signature parity tests, existing tool tests unchanged; default `hub_query=None` path identical. |
| Fail-open | Existing `test_federation_disabled.py` proofs (core/MCP/plugin import without federation/cryptography, plugin never vendors federation). |

### Test environment and CI split

- **Slice 1**: in-process synthetic loopback (`InProcessTransport` + `HubCore` +
  `NodeClient` + `NodeReadApi`) with `FakeClock`, deterministic seed keys, temporary
  synthetic `state.db`/`kanban.db` fixtures. New federation tests carry
  `@pytest.mark.federation` and live in `tests/test_federation_query.py` (module name
  contains `test_federation`, matching the CI JUnit count rule).
- **MCP wiring tests**: unmarked and SDK-based go into `tests/test_mcp_server.py`
  (ignored by core/federation jobs, run in the `mcp` job) using an injected fake
  provider — no cryptography needed. Default-off proofs using only `mcp_server.tools`
  (no SDK) may run in the core job.
- **Isolated TLS test environment** (slice 3): test-only local CA + loopback TLS certs
  generated at test time under `tmp_path` (no external network, synthetic credentials),
  a stdlib `ThreadingHTTPServer`/client wrapping `HubCore.handle` and `LoopbackHttpTransport`
  with certificate verification + Hub fingerprint pinning, negative tests for bad cert,
  hostname mismatch, fingerprint mismatch, and plaintext downgrade refusal. Tests remain
  in the federation job (synthetic, localhost only).
- Never skipped, never weakened: federation tests marked and run in the federation job
  with `--extra federation`; core job runs unmarked tests without cryptography.

## 6. Acceptance criteria (M5c)

- **AC1** 18-tool inventory unchanged; existing tools behave identically without
  `node_key`; additive optional params documented and signature-consistent.
- **AC2** Hub-routed calls use only the seven frozen request kinds; no shell/command/
  path/URL/upload/write kind is accepted by `NodeReadApi` or the node allowlist.
- **AC3** Consumer scope never widens node allowlist or node-side core allowlists;
  default-deny everywhere.
- **AC4** Denied vs not-found is indistinguishable (same state/code/reason).
- **AC5** Summary snapshot ≤64 KiB (24 h TTL), on-demand page ≤256 KiB / ≤200 items,
  budgets/truncation/cursors preserve existing tool parity and paging works via opaque
  Hub continuation tokens.
- **AC6** Unavailable node is `stale`/`unreachable` with `last_good_at`, never `empty`;
  `empty` only from a successful zero-row read; worker-stopped only from positive node
  evidence.
- **AC7** No full-text history or on-demand page persisted at the Hub; response cache
  absent.
- **AC8** Redaction before wire and path/home minimisation; no token/key/body/path in
  audit.
- **AC9** Credential revocation stops queries; reconnect restores them.
- **AC10** Malicious Hub requests (unknown kind, malformed params, oversized body) are
  rejected with coded errors and no file/DB/shell access.
- **AC11** Fail-open tests keep core/MCP/plugin unchanged when federation/cryptography
  is absent or failing.
- **AC12** All the above verified in synthetic loopback + isolated TLS test environments
  on py3.11 and py3.12, ruff/mypy/pytest green as CI runs them; no skips.

## 7. Remaining slices and estimates

Slice 1 (this branch): design doc + query core (`NodeReadApi`, `HubQueryClient`,
continuation tokens, no-oracle/state composition, `NodeClient` explicit-paging fix) +
MCP wiring behind a default-off provider hook + tests. Estimate: 1.5–2 days (done in
this commit series).

- **Slice 2 — boards/tasks/agents/workers via summary + discovery (1.5–2 days).**
  Node summary snapshot builder (bounded ≤64 KiB, redacted, section envelopes for
  `kanban`/`agents`/`workers` with read_at/revision); Hub summary apply/TTL; route
  `fleet_boards`, `fleet_tasks`, `fleet_agents`, `fleet_workers` with `node_key` via
  Hub summary (and/or contract v1.1 list kinds if owner prefers on-demand; needs REVIEW
  + bump); additive `fleet_info.hub` node/status discovery; worker-stopped positive
  evidence rendering. Includes contract-gap decision Q2/Q3.
- **Slice 3 — real transport + isolated TLS test environment (2–3 days).** Hub
  node-protocol HTTP listener on 127.0.0.1 (separate from MCP), real HTTPS client with
  cert/hostname verification + Hub fingerprint pinning, connection pool/timeouts,
  reconnect/backoff, connection-loss tests over real loopback sockets and generated
  local TLS certs; plaintext downgrade refusal; still synthetic credentials only.
- **Slice 4 — credential lifecycle and key storage (2–2.5 days).** Real enrollment /
  invite minting, Ed25519 private key storage with explicit permissions (0600, FleetWatch
  state dir, never Hermes plugin data), rotation overlap, revocation operations + audit,
  consumer token hashing/management CLI; synthetic/dedicated temp dirs in tests.
- **Slice 5 — Hub process + service/startup integration + CLI (1.5–2 days).** Manual
  start commands (`federation serve/hub`, `bridge`), explicit config loading for MCP
  provider, doctor/status extensions, opt-in service templates (not installed), fail-open
  behavior; no auto-start.
- **Slice 6 — end-to-end cross-host demo and M5d checklist runbook (1–1.5 days).**
  Three-host synthetic-data walkthrough (Mac/ThinkPad/Contabo roles), allowlist/budget/
  revocation/outage drills, docs/changelog, README updates; real-host work remains
  owner-run manual per M5d.

Total remaining after slice 1: roughly 8–11 working days for a review-ready M5c, plus a
review buffer (1–2 days) and owner-run real-host verification which is out of CI.

## 8. Open questions

- **Q1 (owner):** confirm replacing M5a's `hub_*` tool family with additive optional
  `node_key`/`cursor` parameters on the existing 18 tools (recommended; keeps inventory
  golden and single entry point).
- **Q2 (owner + REVIEW):** boards/tasks/agents/workers on demand requires new request
  kinds in contract v1.1 (REVIEW pass + version bump) **or** periodic summary snapshots.
  Which does the owner want? Slice 2 is blocked on this.
- **Q3 (owner):** worker-stopped display shape given the closed v1.0 state vocabulary
  (separate `worker_state` field with positive-evidence rule proposed).
- **Q4:** consumer auth for stdio MCP callers (HTTP uses `Authorization: Bearer`);
  proposal: stdio provider configured explicitly with the consumer token from a 0600
  FleetWatch config/secret file, never env discovery of Hermes configs; confirm.
- **Q5:** continuation token lifetime — stateless HMAC tokens bound to consumer token
  are proposed (rotation invalidates them; no server-side state).
