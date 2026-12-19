# Federation (M5b: node/hub core, synthetic only)

M5 federation is a **manual-start, opt-in** node→Hub protocol for bounded operational
summaries. M5b implements the protocol core against the frozen v1.0 contract
(m5-contract.md, commit `cff37c0` on branch `m5d`), but only over in-process and
test-only synthetic transports. Nothing runs automatically and nothing talks to a real
Hub or Hermes profile.

## Status

Implemented in M5b:

- **Crypto/canonical/schemas** – canonical JSON, Ed25519 signing/verification via the
  optional `[federation]` extra (`cryptography>=42`), message schemas, error catalogue
  (`E_*` codes), protocol limits, explicit-JSON config validation, and deterministic
  fake/system clocks.
- **Hub core + store** – SQLite (in-memory or explicit state-dir) hub with invites,
  enrollment, sessions (30s acceptance window, nonce replay guard, heartbeat/backoff),
  `hello`/`hello_ack` with `protocol_versions:["1.0","1.0"]` (min,max range),
  snapshot/delta ingestion, `snapshot_ack` (`accepted:false, request_full:true` for
  delta mismatches and oversize deltas), on-demand requests with allowlist default-deny,
  redaction, paging/budget bounds, consumer summaries (scope + `max_detail`), and
  metadata-only audit events.
- **Node client** – enroll, hello, heartbeat, signed snapshot/delta sends, sequenced
  polling, on-demand responses, backoff/unreachable/stale handling, and bounded
  snapshot degradation: if a `snapshot_delta` exceeds 64 KiB and the Hub asks for a
  full snapshot whose full body also exceeds 64 KiB, the node degrades to a bounded
  summary/truncation projection with coded markers
  (`truncated:true`, `truncation_code:"E_BODY_TOO_LARGE"`, `summary_only:true`)
  instead of raising or looping.
- **CLI (`hermes-fleetwatch federation ...`)** – `status --config PATH`,
  `demo --config PATH`, and `doctor` (optional `--config`), all explicit and not wired
  into any service startup. `doctor` reports crypto availability; with the
  `cryptography` extra absent it returns `enabled:false, code:"E_FEDERATION_DISABLED"`
  and exits `3`. This **federation doctor is separate from the plugin `/fleet doctor`**;
  the plugin's golden doctor checks are unchanged. `status` also embeds the same doctor
  document and `code:"E_FEDERATION_DISABLED"` when disabled.
- **Tests** – `tests/test_federation_contract.py` covers the contract clauses 1–14 plus
  the loopback refusal path, the `E_POLICY_UNAVAILABLE` error-code mapping, and the
  fail-open compatibility test (clause 9: missing or failing federation imports leave
  the plugin parser and core `snapshot`/`findings`/`sessions` commands unchanged).
  Tests that need `cryptography` carry the `@pytest.mark.federation` marker (18 tests);
  the two cryptography-free contract tests (`test_contract_09_fail_open_core_unaffected`
  and `test_error_policy_unavailable_mapping`) stay unmarked and run in the core job.
  `tests/test_federation_disabled.py` also runs without the extra and proves the
  disabled path (`E_FEDERATION_DISABLED` from `federation doctor`, core/MCP/plugin
  imports unaffected, plugin tree never vendors federation or imports `cryptography`).

### CI test split (core vs federation extra)

CI keeps the optional dependency boundaries explicit instead of skipping tests:

- **`test` (core) matrix** — Ubuntu/macOS × Python 3.11/3.12 install `--extra dev`
  only, assert `cryptography` is absent, and run
  `pytest -q -m "not federation"` (ignoring the MCP-only modules). Federation-dependent
  contract tests are *deselected*, while the disabled-path proofs in
  `tests/test_federation_disabled.py` run and pass without `cryptography`.
- **`federation` matrix** — Ubuntu/macOS × Python 3.11/3.12 install
  `--extra dev --extra federation`, first assert `import cryptography` succeeds, then
  require `pytest --collect-only -q -m federation` to collect at least 18 tests, and run
  `pytest -q -m federation -rs --junitxml=...` asserting zero skips, zero failures and
  at least 18 executed tests from the JUnit report.
- **`mcp` job** — single Python 3.12 with `--extra dev --extra mcp`; runs the full suite
  with `-m "not federation"`, keeping the job scoped to the MCP extra while the
  dedicated federation matrix covers the `federation` extra.
- **`lint` job** — installs `--extra dev --extra mcp --extra federation` so mypy
  type-checks `mcp_server/` and `federation/` (including cryptography-backed code) and
  ruff checks all sources and tests.

Not vendored into the plugin: the native plugin copy in `plugin/hermes_fleetwatch/`
intentionally excludes `src/hermes_fleetwatch/federation/` so the plugin core path stays
stdlib-only (62 vendored files, parity checked by `scripts/vendor_plugin.py --check`).
The vendored `__main__.py` hides the `federation` subcommand when the package is absent,
and also fails open on any other exception from the optional federation parser import so
core commands still work.

## Error codes: contract vs implementation-local extensions

`src/hermes_fleetwatch/federation/errors.py::ERROR_CODES` implements every error code
from frozen contract §4, including `E_POLICY_UNAVAILABLE` (`HTTP 503`, retryable). It
also carries **five implementation-local defensive extensions** that are *not* part of
the frozen wire contract; they are listed here for transparency and must not be treated
as contract vocabulary in M5c:

| Code | HTTP | Retryable | Local use |
| --- | --- | --- | --- |
| `E_INTERNAL` | 500 | yes | Defensive hub server boundary catch-all and `error_payload` fallback for unknown codes. |
| `E_QUEUE_DEPTH_EXCEEDED` | 413 | no | Catalogued defensive queue-depth cap; no current code path emits it (queue-full uses contract `E_QUEUE_FULL`). |
| `E_TRANSPORT_UNAVAILABLE` | 503 | yes | Node-local client error when no transport is configured or the synthetic transport raises; never sent by the Hub. |
| `E_STALE_BUDGET` | 200 | yes | Reuses the core status-envelope code in federation node/status documents; not emitted as a wire error. |
| `E_PARTIAL_NODE` | 200 | yes | Reuses the core status-envelope code for degraded/partial projections; not emitted as a wire error. |

## Synthetic demo how-to

```sh
# from the m5b worktree; the extra installs the optional cryptography dependency
uv sync --extra federation --extra dev
printf '{"enabled": true}\n' > /tmp/fleetwatch-federation-demo.json

# doctor document (crypto availability; E_FEDERATION_DISABLED / exit 3 without the extra)
uv run hermes-fleetwatch federation doctor --json

# explicit config validation + availability
uv run hermes-fleetwatch federation status --config /tmp/fleetwatch-federation-demo.json --json

# in-memory Hub + synthetic node: invite → join → hello → heartbeat → snapshot → poll →
# on-demand request/response. Uses deterministic synthetic Ed25519 keys and in-memory
# SQLite; nothing is persisted and no socket is opened.
uv run hermes-fleetwatch federation demo --config /tmp/fleetwatch-federation-demo.json --json
```

The demo ends with `E_ALLOWLIST_DENIED` for the on-demand `task_detail` response because
the default export allowlist is empty (default deny); add explicit `export.kinds` in the
config to exercise allowed detail kinds.

## M5c slice 5: Hub serve, MCP bridge, restored hub_seq, unit templates

Added as narrow, explicit, synthetic-loopback surfaces (still manual-start only):

- **Hub serve (`hermes-fleetwatch federation serve --config PATH`, alias `hub`)** – one
  foreground HTTPS listener with mandatory mutual TLS. It requires explicit absolute
  paths in config for `hub.key_file` (mode 0600 JSON `{"seed": "<64 lowercase hex>"}`),
  `hub.tls_cert_file`, `hub.tls_key_file`, `hub.tls_client_ca_file`, and
  `consumer.auth_file`, plus `hub.consumers.<consumer_id>` scope definitions
  (`nodes`, `boards`, `profiles`, `kinds`, `max_detail`, optional `rate_limit_per_min`).
  Bind defaults to loopback `127.0.0.1`; a non-loopback `listen_host` is refused unless
  `--allow-non-loopback` is passed. There is no plain-HTTP or client-cert-optional mode.
  Node protocol routes are delegated unchanged to `HubCore.handle`.
- **Local consumer bridge endpoint (`POST /v1/consumer/query`)** – authenticated by the
  mode-0600 consumer bearer token plus the mutual-TLS client certificate, and pin-checked
  by the `X-FleetWatch-Hub-Fingerprint` response header. This is a local synthetic bridge
  surface, NOT part of the frozen node↔Hub wire contract. It returns one ordinary M5c
  envelope; invalid/revoked tokens get an HTTP 401 coded refusal.
- **MCP bridge** – `hermes-fleetwatch-mcp --consumer-config PATH` now builds an HTTP
  `hub_query` provider. Explicit `--consumer-tls-ca`, `--consumer-tls-cert`,
  `--consumer-tls-key`, and optional `--consumer-timeout-s` supply the client mTLS
  material (no implicit paths/env discovery). Missing/invalid TLS material fails every
  `node_key` call closed with `E_AUTH_CONFIG_INVALID`; an unreachable Hub yields
  `unreachable` (`E_TRANSPORT_UNAVAILABLE`, `value:null`), never `empty` and never a
  local read. The 18-tool inventory and local calls without `node_key` are unchanged.
- **`hub_seq` persistence/restore** – the Hub persists its identity (`hub_id` and signing
  key fingerprint) in SQLite metadata. Restart with the same store restores the same
  `hub_id` and keeps per-node counters monotonic; a mismatched explicit `hub_id` or a
  different keypair against existing state is refused (`ConfigError`) instead of silently
  resetting counters.
- **Service-unit templates (text only)** – `hermes-fleetwatch federation template
  --config ABS_PATH --format launchd|systemd` renders a launchd plist or systemd user
  unit to stdout. Nothing is installed, no file is written, and no service command is
  ever executed.

## M5c slice 6: cross-host synthetic E2E, minimal setup helpers and two-node runbook

- **Synthetic cross-host E2E** (`tests/test_federation_slice6.py`, marker `federation`)
  drives the existing 18 MCP tools with `node_key` for both a `mac` and an `omarchy`
  synthetic node through `Hub serve` + the MCP HTTP bridge over loopback mutual TLS
  with throwaway certificates.  It proves: local no-`node_key` output is unchanged;
  both nodes answer boards/tasks/task detail/agents/sessions list/session detail;
  denied equals not-found with no allowlist oracle; disconnect becomes `unreachable`
  (`value:null`); targeted durable-evidence `stopped` is returned only while the node
  loop is connected (host-unreachable wins otherwise); revoked consumer and Hub-down
  both fail closed and never fall back to local reads; no skips.
- **Manual setup/join helpers** (`hermes-fleetwatch federation hub-init|node-init|
  invite|join|node-run|revoke`): write only to explicit absolute paths, create
  `0600` files / `0700` dirs, refuse overwrite, never install packages, never open a
  listener except `serve`, and never start a service.  `hub-init` generates a local
  throwaway CA/server/client TLS bundle and redacted consumer auth file; `invite`
  writes a single-use invite only to `--out`; `join` enrolls over explicit mTLS and
  writes the `0600` identity; `revoke` operates on the explicit Hub state.
- **Consumer rate limit** – the contract default is `30` consumer requests per rolling
  60 seconds (`CONSUMER_RATE_LIMIT` in `limits.py`, advertised as
  `consumer_rate_limit_per_min`).  `hub-init --consumer-rate-limit N` sets the
  `rate_limit_per_min` value written into the generated `hub.consumers.<consumer_id>`
  config (positive integer; default `30`).  The two-node runbook explicitly passes
  `--consumer-rate-limit 240` as a documented pilot override, not the contract default.
  `hub-init --consumer-hub-url URL` overrides the consumer auth `hub_url`; the default
  is the loopback `https://127.0.0.1:<listen_port>/v1`, so a remote Mac consumer must
  pass the tunnel URL (e.g. `https://<HUB_TUNNEL_HOSTNAME>:<TUNNEL_PORT>/v1`).
- **Two-node runbook** (`docs/runbook-two-node.md`): Part I synthetic pytest acceptance
  (no real hosts) and Part II owner-run steps for Omarchy/ThinkPad = Hub + local Node and
  Mac = second Node (distinct node_key/identity/config/allowlist; owner-confirmed scope
  placeholders), starting Hub `serve` before `join`; existing Gateway/Telegram MCP/
  FleetWatch MCP entries are never stopped (Hub bridge is an additional server entry).
  Contabo remains deferred.
- **CI**: core test job ignores the new module; the federation job collects and runs
  it; the collection/execution floor is 67 (raised from 62 for the two slice-6 review
  tests covering consumer rate-limit defaults/override and fingerprint prefix handling).

## Explicitly NOT done in M5b (M5c scope)

- **No real connection.** No HTTP/HTTPS/TLS transport, no DNS discovery, no remote Hub
  client, and no listening socket. Only the in-process transport and the test-only
  127.0.0.1 loopback transport exist; the node still refuses production endpoints.
- **No services.** No daemon, launchd/systemd unit, cron job, background scheduler, or
  auto-start; every command is manual and inert unless invoked with an explicit config.
- **No real keys or credentials.** Keys in demos/tests are deterministic synthetic
  Ed25519 keys from seeds; no keyring integration, no key generation wizard, no
  credential provisioning/rotation or secure key storage, and no Hermes profile access.
- **No cross-host UI.** No federation panel in the plugin or MCP server; the plugin
  doctor is untouched and federation stays outside the plugin vendor tree.
- **Remaining for M5c:** real node↔Hub transport and endpoint hardening (TLS, auth,
  replay/clock-skew operations), real enrollment/credential lifecycle and key storage,
  explicit service/startup integration, end-to-end cross-host demo with real
  (non-synthetic) data sources under the contract's allowlists/budgets, and any
  contract revision or new tests required for those surfaces.
