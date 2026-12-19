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
