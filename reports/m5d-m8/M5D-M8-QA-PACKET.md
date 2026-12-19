# M5d / M8 — Real-Host Rollout QA Packet

**Status:** documentation only — QA plan for owner-run execution. No host was contacted, no
host command was executed, no credential was issued, no Tailscale or service state was
changed, and no file outside the repository worktree was written for this packet.
**Date:** 2026-12-19 (JST)
**Companion plan:** `M5D-M8-ROLLOUT-PLAN.md` (project root
`reports/m5d-m8/M5D-M8-ROLLOUT-PLAN.md`, read-only input; this packet does not replace it).
**Scope:** M5d / M8 QA matrix, per-step evidence checklist, owner-run command checklist
(read-only first), evidence redaction rules, abort/rollback triggers, and the shortest path to
real-host deployment.

**Authority / inputs (read-only):**

- `M5D-M8-ROLLOUT-PLAN.md` — approved-order rollout plan
  **ThinkPad Hub → Mac Node → Contabo Node**, gates **G0–G8**, preflight rows **C1–C12,
  T1–T5, M1–M4, B1–B5**, steps **0–14**, drills **D1–D13**, risks **R1–R16**.
- `docs/design/m5-hub-federation.md` — frozen Hub/Tailscale design, decisions D1–D14,
  residual owner questions R1–R5.
- `docs/design/m5-contract.md` and `docs/design/m5-contract-v1.1-delta.md` — normative wire
  contract (v1.0 base plus additive v1.1 delta; confirm the installed contract version at
  G0 before host work).
- `docs/ops-update.md`, Hermes update research and v1.0.7 compatibility evidence referenced
  by the rollout plan.

**Verification labels used below**

- **[FACT-REPO]** — read in this project's docs or git history.
- **[FACT-OWNER]** — supplied by the owner for the rollout plan (Hermes versions and order).
- **[UNVERIFIED-HOST]** — not yet observed on the real host; owner must record it during
  preflight/execution.
- **[SKETCH]** — command shape from the frozen design skeleton, not necessarily implemented
  on the branch being rolled out. Confirm exact binary, flags, config schema, and output
  fields against the merged M5c slice-5/6 implementation **before** running.

**Hard boundaries for this packet**

- Nothing in this document is approval. Every gate and every distinct owner approval listed
  in the rollout plan §5 remains separate; no approval is implied by a previous gate passing
  or by the word "continue".
- No agent makes host calls, reads `~/.hermes` outside the repository, contacts Tailscale
  admin, or handles credentials for this rollout. All evidence is owner-recorded.
- One host at a time: complete a step, record its evidence, pass the gate, then start the
  next host. No host is touched in parallel with another host's write step unless the owner
  explicitly changes that rule.
- No Hermes update, no gateway restart, no Contabo environment change, no service-template
  install, and no Funnel enablement are part of M5d/M8.

---

## 1. How to use this packet

1. Before Step 1, confirm **G0** and record the exact FleetWatch release commit and CI run.
2. For each step, use the matching row(s) in the **QA test matrix** (§2) as the test script
   and the matching entry in the **evidence list** (§3) as the expected record.
3. Run only the **read-only** owner commands (§4.1) during preflight. Any command that
   writes config, starts a process, touches Tailscale admin, issues keys, or changes an
   allowlist requires the specific separate approval noted in §4.2 and §7.
4. Record evidence in the owner's local evidence store using the naming convention below and
   apply §5 redaction rules before saving or pasting anything into a report.
5. If any abort/rollback trigger in §6 fires: stop at that step, execute the per-step
   rollback, record the trigger and evidence, and do not proceed to the next gate.

**Evidence naming convention (suggested, owner-local):**

`E<step>-<host>-<check>-<YYYYMMDDTHHMMSSZ>.txt` (or `.json` for `--json` output), where
`<host>` is `thinkpad`, `mac`, or `contabo`. Store one directory per rollout date/session.
Evidence files should be owner-readable only (0600/0700 local permissions).

**Result vocabulary:** `PASS` (observed and matches pass criteria), `FAIL` (observed and
violates pass criteria), `BLOCKED` (could not run; record why), `UNVERIFIED` (not yet
observed), `NO-GO` (stop condition hit; link abort record).

---

## 2. QA test matrix

### 2.1 Step-level rollout matrix

Each row maps to a rollout step in `M5D-M8-ROLLOUT-PLAN.md` §3. "Evidence" refers to §3
below. `[SKETCH]` commands must be confirmed against the merged slice-5/6 implementation.

| QA ID | Step | Host | Test objective (what is verified) | Method / reference | Pass criteria | Fail / NO-GO criteria | Evidence | Gate |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| QA-00 | 0 | none (local) | Release is the reviewed, CI-green M5c slices 3–6 commit, contract state is settled, no required owner answer is open, package/checksum prepared | Local git/CI inspection; contract diff check; Q1–Q5/R1–R5 record check; `COMPAT-V107-34` + `scheduled_until` fix presence; synthetic `federation demo --config` default-deny check [FACT-REPO]/[SKETCH] | Clean tree; exact commit recorded; CI green incl. federation matrix, disabled-path proofs, ruff/mypy, plugin/v1.0.7 evidence; contract v1.0 unchanged or properly bumped/reviewed; all owner questions recorded; this plan + approval list approved; package identified/checksummed | Slices incomplete; synthetic-only transport; unanswered Q/R; dirty/unknown commit; CI red; v1.0.7 compat fix missing; contract changed without review/bump | E-00 | G0 |
| QA-01 | 1 | ThinkPad | Preflight is complete, read-only, and free of stop conditions | Owner runs C1–C12 + T1–T5 read-only (§4.1); records timestamps/host labels/labels | Every row recorded; backup of all ThinkPad profile state verified; T1 bare `hermes-gateway.service` is **not** pinned to a named profile; Funnel empty/absent; paths/disk ready; quiet-window counts observed; no write occurred | Bare gateway unit pinned to named profile (#169136); Funnel active/attribute present; backup unverified; public/unsafe bind or paths; secrets in notes/evidence; any write during preflight | E-01 + E-01-C*, E-01-T* | G1 |
| QA-02 | 2 | ThinkPad | Install isolated FleetWatch federation runtime without changing Hermes | Separate standalone env with `[federation]` extra from pinned source [SKETCH]; `federation doctor --json`; `cryptography` import; plugin doctor/CLI/tools check; listener check; gateway PID/start-time check | `doctor` shows `enabled:true, state:"ok"`; `cryptography` imports in that env; plugin/CLI behavior unchanged; no new FleetWatch listener; gateway PID/start time unchanged; no Hermes update/restart; no plugin vendor install | Install touched Hermes env/profile; gateway changed; federation extra missing; plugin tree changed; new unexpected listener; package installed via `--no-deps` bypass | E-02 | G2 precondition |
| QA-03 | 3 | ThinkPad | Hub config/data paths exist with explicit owner-approved values and modes | `hub init --data-dir ...` [SKETCH] after approval; write explicit `hub.json`; validate unknown keys rejected; `federation status --config ... --json`; mode/ownership check; process-listener check | Paths/modes 0700 dir / 0600 config; config validates; status flags match approved paths/listen mode/limits; no Hub process started; no other key/secret written by init; Hermes plugin unchanged | Init writes unexpected secret; wrong modes; config rejects/accepts wrong values; Hub auto-started; Hermes paths touched | E-03 | G2 |
| QA-04 | 4 | Tailscale admin (owner) | Network perimeter and Serve are configured safely without Funnel or broad allow-all | Owner admin console: non-sensitive name, MagicDNS/HTTPS/CT acknowledgement; grants/`tagOwners` with policy tests; Serve mapping to `127.0.0.1:<port>`; `serve status`; `funnel status` | Policy tests pass (node→Hub tcp:443 only, deny others, no residual default allow-all); Serve shows expected mapping; Funnel empty and node attribute absent; backend not exposed on tailnet interface in Serve mode | No explicit Tailscale admin approval; default allow-all unresolved; Funnel active; backend publicly/tailnet exposed when Serve mode chosen; CT/FQDN sensitive | E-04 | G2 |
| QA-05 | 5 | ThinkPad | Hub starts in foreground on loopback only and stops/restarts cleanly | `hub serve --foreground` [SKETCH] after approval; `lsof -nP -iTCP -sTCP:LISTEN`; Hub status JSON; log inspection; Ctrl-C and restart | Listener binds `127.0.0.1:<port>` only; no `0.0.0.0`/public/tailnet bind in Serve mode; status works; logs contain no secrets; gateway unchanged; Ctrl-C clean and restart preserves state | Wrong/public bind; port conflict; secret in logs; gateway touched; Hub not cleanly stoppable; state changed unexpectedly | E-05 | G3 |
| QA-06 | 6 | ThinkPad | Colocated ThinkPad node enrolls with separate install-unit identity, pinned fingerprint, empty allowlist | `invite create --ttl 15m --node-key ... --home ...` with `--invite-file`/stdin; `setup --role node`; `node join --hub ... --invite-file ...` [SKETCH]; `node run --foreground`; second-use/expired/invalid invite attempts; inspect key path/mode | Invite single-use (`E_INVITE_USED` on reuse); invalid/expired coded error; join_ack fingerprint matches out-of-band approved value; Hub records `^connected` only after signed hello/heartbeat; export allowlist empty ⇒ no board/session data; no plaintext token/key in Hub DB/audit; key not under `plugin-data`; local Hermes tools unchanged | Invite token in logs/history; fingerprint mismatch accepted; reused invite accepted; key under `plugin-data` or weak mode; allowlist non-empty without approval; Hermes tools changed | E-06 | G3 |
| QA-07 | 7 | ThinkPad (+ tailnet) | Serve carries the 25 s long-poll and reconnect behavior; cert baseline recorded | Owner-run retained slice-5 verification through served HTTPS; 25 s poll; transport interruption/reconnect; `tailscale ping`/status direct-vs-DERP; cert expiry observation | 25 s poll completes within expected bound without cutoff/buffering; reconnect recovers; `E_SESSION_UNKNOWN` handled by re-hello with exponential backoff (no tight loop); no plaintext downgrade; cert expiry/issuer recorded | Long-poll fails/cut short/buffered; tight reconnect loop; plaintext downgrade accepted; unknown fixed-proxy assumption; cert expiry not recordable | E-07 | G3 |
| QA-08 | 8 | Mac | Mac preflight is clean, read-only, and no Hermes/gateway restart is required | Owner runs C1–C12 + M1–M4 read-only (§4.1); record exact v1.0.7, plugin commit/fix, 18-tool evidence, collector lock, Tailscale/DERP, backup, active work | All rows recorded; no stop condition; Mac identity `(node_key, home_rel)` recorded; v1.0.7 installed plugin includes `scheduled_until` fix and 18 tools unchanged; no write performed | Missing v1.0.7/plugin fix/18-tool evidence; collector conflict; backup unverified; restart appears required; any write during preflight | E-08 + E-08-C*, E-08-M* | G4 |
| QA-09 | 9 | Mac | Mac node installs, joins, and reports `^connected` without touching Hermes | Separate env `[federation]`; `doctor --json`; invite created on Hub with `--invite-file`; `setup`/`node join` [SKETCH]; confirm fingerprint; empty allowlist; `node run --foreground` | `doctor` enabled/ok; Hub state `^connected`; heartbeat/snapshot accepted (`snapshot_ack`); summary ≤64 KiB default-deny; redaction spot-check pass; node opens no listening socket; 18 tools unchanged; Hub shows only configured node; no gateway restart/plugin edit | Join/fingerprint failure; node listening socket; snapshot too large/leaks; allowlist non-empty; Hermes gateway/plugin touched; 18-tool regression | E-09 | G4 |
| QA-10 | 10 | Mac (+ Hub) | First owner-named allowlist pilot is minimal, summary-only, no-oracle, redacted | `export allow --board <slug> --profile <profile>` [SKETCH] with minimal explicit entry; owner-created consumer token stored 0600 per Q4; MCP hub-routed reads; allowed vs out-of-scope vs missing; synthetic-secret redaction test; paging/token integrity; budget check | Only named node/board/profile visible; out-of-scope denied like missing (byte-identical no-oracle `E_NOT_FOUND`/`unknown`); Hub stores no full-text history/cache; consumer scope cannot widen node allowlist; synthetic secret absent from wire/Hub/logs; budgets/paging/opaque cursor pass; 18-tool golden/default-off unchanged | Data wider than allowlist; existence leaks; redaction failure; plaintext/non-opaque cursor; full text stored/cached; consumer widening; 18-tool change | E-10 | G5 |
| QA-11 | 11 | Contabo | Owner-approved read-only preflight records exact environment and verifies no writes | Owner runs C1–C12 + B1–B5 read-only (§4.1) in approved window; no installs/updates/service changes/writes | Exact existing Hermes v1.0.x/Python/plugin recorded; schema 35/`project_id`, `scheduled_until` values recorded; Tailscale/DERP recorded; standalone bridge feasibility/disk recorded; no-touch attestation; decide path only from recorded facts (default standalone bridge) | Any change to Contabo env; preflight writes; unrecorded version/schema; bridge claimed feasible without evidence | E-11 + E-11-C*, E-11-B* | G6 |
| QA-12 | 12 | Contabo | Standalone bridge joins and reads real schema without touching Hermes v1.0.x or gateway | Independent FleetWatch env/standalone bridge [SKETCH]; `doctor`; invite via `--invite-file`; setup/join/fingerprint; empty allowlist; foreground bridge; schema/field checks; read-only DB mtime check | `^connected` on Hub; snapshot/heartbeat valid against real schema (no fabricated `empty`); `scheduled_until` handled without dropped fields/`status_known:false`; default-deny empty allowlist; no Hermes/Kanban write; no listening socket; Contabo plugin/CLI unchanged; no gateway touched; Hermes env byte-for-byte untouched | Hermes env changed; schema/version mismatch unhandled; fabricated `empty`; bridge writes DB; listening socket; plugin/CLI changed; gateway touched | E-12 | G6 |
| QA-13 | 13 | all | Cross-host verification and drills D1–D13 pass; owner accepts operational state | Owner-run drills per §2.3 below, spread over ≥2 sessions for stale/unreachable/TTL observations; secret/log scan; Hermes unchanged proof | D1–D13 recorded PASS; revocation/re-enroll/outage/backup-restore verified; zero secret hits; Hermes/Kanban unchanged; stale/unreachable never shown as `empty` | Any unexplained drill failure; `empty` for stale/unreachable; revocation not immediate/terminal; fail-open broken; secret found; Hermes/Kanban modified | E-13-D1…D13 | G7 |
| QA-14 | 14 | later | Service templates are **not** part of M5d/M8 | Deferred; separate proposal and written approval if ever requested | No unit/plist installed or run during M8 | Any auto-install/run during M8 | none | G8 (out of scope) |

### 2.2 Preflight test matrix (read-only)

All rows are owner-run, read-only, and recorded with timestamp + host + verification label.
Full descriptions are in `M5D-M8-ROLLOUT-PLAN.md` §2.

| ID | Host(s) | Check | Pass record | Fail / stop condition |
| --- | --- | --- | --- | --- |
| C1 | all | Hermes version/install mode (`hermes --version`; git HEAD/tag) | Mac/ThinkPad = v1.0.7 [FACT-OWNER]; Contabo exact v1.0.x recorded, not updated | Unexpected version; Contabo changed; unrecorded value |
| C2 | all | Runtime interpreter version (Hermes and FleetWatch env separately) | Hermes v1.0.7 Python recorded (3.14 expected [FACT-REPO]); FleetWatch 3.11/3.12 env checked separately | Venv must be rebuilt (out of scope) |
| C3 | all | FleetWatch commit matches Step 0 CI-green release commit | Clean tree, exact commit match | Mismatch or dirty tree |
| C4 | all | Federation extra in FleetWatch env (`federation doctor --json` / `import cryptography`) | `enabled:true, state:"ok"` or crypto import in env | `E_FEDERATION_DISABLED` without approved install |
| C5 | all | Tailscale version/backend/connectivity/path | Version, backend state, `ping` direct-vs-DERP recorded | Unreachable/unexpected backend; record as [UNVERIFIED-HOST] until observed |
| C6 | all | MagicDNS/HTTPS/Serve/Funnel state (`serve status`, `funnel status`, admin state) | Serve mapping as approved; Funnel empty; CT acknowledged | Funnel enabled/present; unapproved Serve/HTTPS |
| C7 | all | Listening ports (`lsof -nP -iTCP -sTCP:LISTEN` or host equivalent) | Hub only `127.0.0.1` or approved tailnet IP; nodes open no FleetWatch socket; no public bind | Public or unexpected bind; node listening |
| C8 | all | Hermes data health read-only (`mode=ro`; `PRAGMA table_info(sessions/tasks)`, schema_version) | v1.0.7: sessions schema 35/`project_id`; Contabo actual recorded; no write/migration | Opened read-write; migration triggered; schema mismatch unrecorded |
| C9 | all | Identity input `(node_key, home_rel)` per install unit; flags | Recorded from install unit; no invented key; malformed ⇒ provisional noted | Missing/malformed `install_id` claimed joinable; key collision ignored |
| C10 | all | Single collector / plugin state (`collector.lock`, plugin list) | One collector per unit; plugin state recorded; lock not acquired | Second collector started; lock changed; plugin state unknown |
| C11 | all | Disk/paths/backup verification | Free space; target paths new/empty; Hermes profile backup verified | Backup unverified; paths colliding with existing data; insufficient disk |
| C12 | all | Active work / quiet window (kanban, cron, gateway state) | Counts observed and recorded; zero active work if any restart-like action | Active work treated as quiet without evidence |
| T1 | ThinkPad | systemd user gateway unit layout (`systemctl --user cat/show hermes-gateway.service`) | Unit layout recorded; NOT a bare unit pinned to a named profile | Bare `hermes-gateway.service` pinned to named profile ⇒ NO-GO |
| T2 | ThinkPad | Hermes config version/plugin load state (read-only) | Recorded; no `migrate_config` run | Migration hang/slow plugin requiring migration |
| T3 | ThinkPad | Gateway health/drain baseline | Baseline recorded; active work/drain state known | Unexpected gateway change required |
| T4 | ThinkPad | Hub prerequisites (uv/python, disk, FQDN choice non-sensitive, Serve state) | Recorded; paths/FQDN acceptable | Unsafe/sensitive FQDN or missing prerequisites |
| T5 | ThinkPad | Serve cert baseline (expiry/issuer) | Baseline recorded for validation window | Cannot observe/record cert baseline |
| M1 | Mac | v1.0.7 and FleetWatch MCP surface (18 tools; plugin fix included) | 18-tool result and `scheduled_until` fix confirmed | 18-tool regression or missing fix |
| M2 | Mac | Desktop app/running processes | Recorded; stale gateway noted; no restart needed | Desktop running from same checkout blocks or forces restart |
| M3 | Mac | FleetWatch checkout/env, `doctor --json`, `collector.lock` | Matches release; env usable; lock state recorded | Mismatch, missing extra, collector conflict |
| M4 | Mac | Pilot profile/install unit chosen | `(node_key, home_rel)` recorded; default empty allowlist | No unit recorded; non-empty allowlist before approval |
| B1 | Contabo | Exact Hermes version/runtime/plugin list | Exact v1.0.x/Python/plugin recorded; untouched | Any change/update |
| B2 | Contabo | Schema fixtures (`sessions` 35/`project_id`, `scheduled_until`) | Actual values recorded read-only | Schema mismatch handled by writing/migration |
| B3 | Contabo | Standalone stdlib bridge feasibility/disk | Python/env/disk facts recorded; no install in preflight | Preflight installs anything |
| B4 | Contabo | Tailscale version/DERP path/firewall/outbound 443 | Recorded | Blocked path not documented |
| B5 | Contabo | No-touch attestation | Attestation recorded | Any update/plugin/service/Kanban change |

### 2.3 Drill matrix (Step 13, owner-run, not CI)

| Drill | Action | Pass criteria | Evidence |
| --- | --- | --- | --- |
| D1 Snapshot/summary | Allowlist one board per node (owner-approved); let snapshots arrive | Summary ≤64 KiB; Hub stores summary only; no full-text/history table; revision/read_at correct | E-13-D1 |
| D2 On-demand detail + paging | Call allowed `task_detail`/`session_messages`/`session_search` with `node_key`; page 2 with Hub continuation token | Opaque Hub cursor only; tampered/cross-node/cross-kind rejected; bounded pages; redaction before wire | E-13-D2 |
| D3 Allowlist/no-oracle | Request allowed, out-of-scope, missing, denied targets | Allowed works; denied and missing byte-identical no-oracle; consumer scope never widens node allowlist | E-13-D3 |
| D4 Partition states | Stop one node bridge; observe at 90 s and 180 s; restart | `connected` → `stale` (≤90 s) → `unreachable` (>180 s) with `last_good_at`, never `empty`; reconnect `connected`; no local block | E-13-D4 |
| D5 Revocation | Revoke node credential at Hub (`--credential`/`--node-key`) | Next Hub request refused `E_REVOKED`; node stops auto-retry with 5 min auth backoff; revoked terminal; last-good retained | E-13-D5 |
| D6 Re-enrollment | New invite after revocation; join again | Success only with explicit owner action; single-use enforced; audit metadata-only | E-13-D6 |
| D7 Revoked/expired/used invite | Attempt each | Coded terminal error, no credential; no plaintext token in Hub DB/logs | E-13-D7 |
| D8 Timeout/outage/fail-open | Drop Hub reachability while Hermes runs; test unreachable/rate-limited | Hermes startup/tools/gateway unaffected; bounded queue; exponential backoff with jitter; no token spend/blocking turns | E-13-D8 |
| D9 Hub restart/backup | Restart Hub foreground; optionally restore Hub metadata backup into scratch dir | Hub returns; `hub_seq` contract behavior (no replay, node fast-forward/re-hello); no re-enroll; counters per-node isolated | E-13-D9 |
| D10 Rate limits/quota | Burst consumer calls; repeat hellos; concurrent polls | `E_RATE_LIMITED` with retry_after; suspect flag rules per contract; audits metadata-only | E-13-D10 |
| D11 Secret/log scan | Scan FleetWatch/Hub logs and artifacts for tokens/keys/bodies/paths | Zero hits | E-13-D11 |
| D12 25 s Serve long-poll + cert record | Repeat with Mac and Contabo peers; re-check cert expiry | Poll completes; no proxy-buffering failure; cert renewal/expiry observed and recorded | E-13-D12 |
| D13 Hermes unchanged proof | Compare pre/post Hermes plugin/CLI behavior and DB mtimes | No Hermes/Kanban writes by FleetWatch; 18 tools unchanged; collector lock respected | E-13-D13 |

---

## 3. Per-step pass/fail evidence list

Record one row per evidence item. A gate may pass only when all its required rows are `PASS`
(or explicitly owner-waived with rationale); any `NO-GO` row blocks the next step. Never put
secrets, tokens, keys, bodies, or full profile content in evidence (see §5).

### E-00 — Step 0 release and approvals (G0)

- [ ] `E-00-commit.txt`: `git rev-parse HEAD`, `git status --short`, branch/tag, date/time (UTC + local).
- [ ] `E-00-ci.txt`: CI run URL/ID, exact commit, all required jobs green (lint, core matrix py3.11/3.12, federation matrix py3.11/3.12, plugin, mcp, build-pyz as applicable).
- [ ] `E-00-contract.txt`: contract version in effect (v1.0 + v1.1 delta pointer as frozen at G0) and confirmation of no unreviewed wire change.
- [ ] `E-00-answers.txt`: recorded owner answers to Q1–Q5 and R1–R5 (decision IDs only; no secrets).
- [ ] `E-00-approval.txt`: owner approval of rollout plan + separate approval list; package/wheel/checkout identifier and checksum.
- [ ] `E-00-compat.txt`: `COMPAT-V107-34` evidence reference + `scheduled_until` fix inclusive.
- [ ] `E-00-demo.txt`: synthetic `federation demo --config` result with default-deny allowlist; no errors [SKETCH].
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-01 — Step 1 ThinkPad preflight read-only (G1)

- [ ] `E-01-C1…C12`: one record per common check with timestamp, host label, observed value, verification label (`FACT-HOST-READ` once observed).
- [ ] `E-01-T1`: gateway unit layout (`FragmentPath`, `ActiveState`, `MainPID`, unit list) and explicit bare-unit-pinned check.
- [ ] `E-01-T2…T5`: config version/plugin load notes, gateway health/drain baseline, Hub prerequisites, Serve cert baseline.
- [ ] `E-01-backup.txt`: verified full backup of every ThinkPad Hermes profile (`state.db`, `kanban.db`, `config.yaml`, `gateway_state.json` + WAL/SHM), verification method, timestamp.
- [ ] `E-01-no-write.txt`: attestation that preflight performed no config/package/service/Tailscale-admin/write action.
- [ ] `E-01-identity.txt`: `(node_key, home_rel)` for ThinkPad Hub colocated-node install unit (no private material).
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-02 — Step 2 ThinkPad FleetWatch runtime install (pre-G2 / G2 input)

- [ ] `E-02-install.txt`: exact FleetWatch env path, release commit/package, extras installed (`federation`), commands run (no secrets).
- [ ] `E-02-doctor.json`: `federation doctor --json` ⇒ `enabled:true, state:"ok"`.
- [ ] `E-02-crypto.txt`: `cryptography` import/version in that env.
- [ ] `E-02-hermes-unchanged.txt`: `hermes fleetwatch doctor` / plugin/CLI checksum or status before/after; gateway PID/start time before/after; no Hermes update/restart.
- [ ] `E-02-listener.txt`: `lsof`/port check showing no new FleetWatch listener; `plugin-data` contains no federation key/package.
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-03 — Step 3 Hub init/config (G2)

- [ ] `E-03-approval.txt`: owner approval of data/config paths, listen mode, provisional limits (contract §6).
- [ ] `E-03-paths.txt`: exact new paths, 0700 dir / 0600 config modes, free-space/ownership check.
- [ ] `E-03-config.txt`: `hub.json` non-secret values (enabled, hub_id, listen, state_dir, limits); confirmation unknown keys rejected; no other secrets written.
- [ ] `E-03-status.json`: `federation status --config ... --json` expected flags; no Hub process started.
- [ ] `E-03-hermes.txt`: Hermes plugin/paths unchanged.
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-04 — Step 4 Tailscale admin + Serve (G2/G3)

- [ ] `E-04-approval.txt`: separate Tailscale admin approval; CT publication acknowledgement; non-sensitive Hub FQDN recorded.
- [ ] `E-04-policy.txt`: grants/`tagOwners` and policy test results (node→Hub tcp:443 allowed; other paths denied; no residual allow-all).
- [ ] `E-04-serve.txt`: `tailscale serve status` showing expected mapping to `127.0.0.1:<port>`.
- [ ] `E-04-funnel.txt`: `tailscale funnel status` empty and Funnel node attribute absent.
- [ ] `E-04-bind.txt`: backend not exposed on tailnet interface in Serve mode.
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-05 — Step 5 ThinkPad Hub foreground start (G3)

- [ ] `E-05-approval.txt`: owner approval for foreground process start (no service install).
- [ ] `E-05-bind.txt`: `lsof`/port output showing only `127.0.0.1:<port>` (or approved tailnet IP only for direct mode).
- [ ] `E-05-status.json`: Hub/`federation status` output expected.
- [ ] `E-05-logs.txt`: log excerpt with no secrets/tokens/keys.
- [ ] `E-05-hermes.txt`: gateway unchanged (PID/start time/health); Hub stop/restart clean and state preserved.
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-06 — Step 6 ThinkPad colocated node setup/join (G3)

- [ ] `E-06-approval.txt`: invite issuance + join/fingerprint-pin approval; invite token never recorded (file path/handle only, then deleted).
- [ ] `E-06-invite-errors.txt`: second use ⇒ `E_INVITE_USED`; invalid/expired coded errors.
- [ ] `E-06-join.txt`: fingerprint verification result; join_ack fingerprint matches out-of-band value; `^connected` observed.
- [ ] `E-06-allowlist.txt`: export allowlist empty; Hub sees no board/session data.
- [ ] `E-06-key.txt`: local Ed25519 key path/mode 0600 under FleetWatch identity dir; `plugin-data` contains no key; Hub DB/audit scan shows no plaintext token/key.
- [ ] `E-06-hermes.txt`: local Hermes tools unchanged.
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-07 — Step 7 25 s Serve long-poll acceptance (G3)

- [ ] `E-07-approval.txt`: real-tailnet validation window approval.
- [ ] `E-07-poll.txt`: 25 s poll timing/result through Serve; expected bound met; no cutoff/buffering.
- [ ] `E-07-reconnect.txt`: transport interruption/reconnect behavior; `E_SESSION_UNKNOWN` re-hello with exponential backoff; no plaintext downgrade.
- [ ] `E-07-network.txt`: `tailscale ping`/status direct-vs-DERP; Serve cert expiry/issuer baseline.
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-08 — Step 8 Mac preflight read-only (G4)

- [ ] `E-08-C1…C12`: common checks with timestamp/host/labels.
- [ ] `E-08-M1…M4`: v1.0.7 + 18-tool/plugin-fix evidence; Desktop/process state; FleetWatch env/doctor/collector lock; chosen pilot install unit `(node_key, home_rel)`.
- [ ] `E-08-backup.txt`: Mac profile backup verified; no write during preflight.
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-09 — Step 9 Mac node install/join (G4)

- [ ] `E-09-approval.txt`: host/install/invite/fingerprint approval recorded separately.
- [ ] `E-09-doctor.json`: `federation doctor --json` enabled/ok in separate env.
- [ ] `E-09-join.txt`: `^connected`; heartbeat/`snapshot_ack` accepted; summary ≤64 KiB default-deny; redaction spot-check; Hub sees configured node only.
- [ ] `E-09-isolation.txt`: node no listening socket; 18 tools unchanged; no Hermes gateway restart or plugin modification.
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-10 — Step 10 Mac allowlist pilot (G5)

- [ ] `E-10-approval.txt`: allowlist/scope approval + consumer token issuance approval (Q4 storage mechanism); no token value recorded.
- [ ] `E-10-scope.txt`: only named node/board/profile returned; out-of-scope vs missing byte-identical no-oracle; consumer cannot widen node allowlist.
- [ ] `E-10-redaction.txt`: synthetic-secret test shows no secret on wire/Hub/logs; redaction check pass.
- [ ] `E-10-storage.txt`: Hub stores no full-text history/response cache; 24 h summary TTL behavior noted.
- [ ] `E-10-budget.txt`: budgets/truncation/paging/opaque cursor pass; 18-tool golden and default-off unchanged.
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-11 — Step 11 Contabo preflight read-only (G6)

- [ ] `E-11-approval.txt`: approved read-only window; explicit no-install/no-update/no-write constraints.
- [ ] `E-11-C1…C12`: common checks; `B1…B5`: exact v1.0.x/Python/plugin, schema values (`sessions` 35/`project_id`, `scheduled_until`), Tailscale/DERP, bridge feasibility/disk, no-touch attestation.
- [ ] `E-11-path.txt`: plugin vs standalone bridge decision based only on recorded facts (default standalone stdlib bridge).
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-12 — Step 12 Contabo standalone bridge install/join (G6)

- [ ] `E-12-approval.txt`: separate approvals for host connection, bridge install, invite issuance, join/fingerprint, explicit Contabo Hermes no-touch confirmation.
- [ ] `E-12-doctor.json`: federation enabled/ok in independent env.
- [ ] `E-12-join.txt`: `^connected`; heartbeat/snapshot valid against recorded real schema; no fabricated `empty`; `scheduled_until` handled without dropped fields/`status_known:false`.
- [ ] `E-12-isolation.txt`: default-deny empty allowlist; no Hermes/Kanban writes; no listening socket; Contabo plugin/CLI unchanged; gateway untouched; Hermes v1.0.x env byte-for-byte untouched (timestamps/checksums).
- [ ] Result: PASS / FAIL / NO-GO — reason:

### E-13 — Step 13 drills and acceptance (G7)

- [ ] `E-13-D1` … `E-13-D13`: one record per drill with action, observed result, pass/fail, timestamp, host labels.
- [ ] `E-13-secrets.txt`: D11 secret/log scan result — zero hits.
- [ ] `E-13-hermes-proof.txt`: D13 Hermes/Kanban pre-post diffs/mtimes — unchanged; 18 tools unchanged; collector lock respected.
- [ ] `E-13-review.txt`: owner accepts operational state; any residual [UNVERIFIED-HOST] items listed; decision on service templates (deferred).
- [ ] Result: PASS / FAIL / NO-GO — reason:

---

## 4. Owner-run command checklist (read-only first)

Run these as the owner on the named host, never automatically. Capture only redacted
metadata per §5. `[SKETCH]` commands are not verified as implemented on this branch; confirm
against the merged M5c slice-5/6 CLI before use. Do not guess config paths or invent
`node_key` values.

### 4.1 Read-only preflight commands (allowed in preflight window)

**Common to every host (C1–C12):**

```sh
hermes --version
# FleetWatch checkout (if present): record commit and clean/dirty state
git -C <fleetwatch-checkout> rev-parse HEAD
git -C <fleetwatch-checkout> status --short
# Federation extra / doctor (in the FleetWatch env; adjust invocation to the env entry point)
hermes-fleetwatch federation doctor --json
# Python/runtime versions for Hermes and FleetWatch env (report versions only)
python3 --version
# Tailscale state (no secrets; do not enable Funnel or change admin config)
tailscale version
tailscale status
tailscale status --json
tailscale ping <hub-fqdn>
tailscale serve status
tailscale funnel status
# Listening ports (read-only; adapt to host tooling if lsof unavailable)
lsof -nP -iTCP -sTCP:LISTEN
# Hermes data health: open strictly read-only, never read-write, never trigger migration
python3 - <<'PY'
import sqlite3
from pathlib import Path
for name in ("state.db", "kanban.db"):
    path = Path("<profile-dir>") / name
    if not path.is_file():
        print(name, "missing")
        continue
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        for table in ("sessions", "tasks"):
            cols = [row[1] for row in con.execute(f"PRAGMA table_info({table})")]
            if cols:
                print(name, table, cols)
        try:
            print(name, "user_version", con.execute("PRAGMA user_version").fetchone())
        except sqlite3.DatabaseError:
            pass
    finally:
        con.close()
PY
# Plugin/collector state (read-only; do not acquire collector.lock)
hermes plugins list --plain --no-bundled
hermes plugins show hermes-fleetwatch
ls -l <profile-dir>/collector.lock 2>/dev/null || true
# Disk space and target path existence (read-only)
df -h <data-volume> <config-volume>
ls -ld <hub-data-dir> <hub-config-dir> 2>/dev/null || true
```

**ThinkPad additional (T1–T5, read-only):**

```sh
systemctl --user cat hermes-gateway.service
systemctl --user show hermes-gateway.service -p FragmentPath -p ActiveState -p MainPID
systemctl --user list-units 'hermes*'
# Read config version / plugin load notes only; do not run migrate_config
# (print only the relevant non-secret key/version fields, never full config with secrets)
# Gateway health/log baseline: use existing read-only status/log commands, redact tokens
# Record Serve cert expiry/issuer observation from serve status / proxy observation
```

**Mac additional (M1–M4, read-only):**

```sh
hermes --version
# Existing FleetWatch MCP --check / stdio harness result; 18-tool listing (do not print bodies)
hermes-fleetwatch federation doctor --json
ls -l <hermes-home>/plugin-data/collector.lock 2>/dev/null || true
# Read-only profile/board listing to choose one pilot install unit (no content dump)
# Record whether Hermes Desktop is running from the same checkout (process list)
```

**Contabo additional (B1–B5, read-only; owner-approved window):**

```sh
hermes --version
python3 --version
hermes plugins list --plain --no-bundled
# Same read-only SQLite PRAGMA checks as C8; record exact schema values, do not write
# tailscale version / status / ping <hub-fqdn>; record direct-vs-DERP and outbound path
df -h <data-volume> <config-volume>
# Record no-touch attestation: no update, no plugin change, no service change, no Kanban write
```

### 4.2 Write / state-changing commands — approval-gated, `[SKETCH]`

Do **not** run any of the following during preflight. Each requires its own owner approval
from rollout plan §5 and G-gate; confirm exact syntax against the merged slice-5/6 CLI.
Never type a token on the command line or let it enter shell history; use `--invite-file` or
stdin and owner-controlled 0600 files.

| Action | Command shape [SKETCH] | Approval required | Step/Gate |
| --- | --- | --- | --- |
| Install FleetWatch federation env on ThinkPad | `uv sync --extra federation` in pinned checkout, or wheel with `[federation]` | Host access + package install | Step 2 / G2 |
| Hub init/config | `hermes fleetwatch hub init --data-dir ~/.local/share/fleetwatch-hub`; write `~/.config/fleetwatch-hub/hub.json` | Paths/listen mode/limits | Step 3 / G2 |
| Tailscale admin changes | Admin console only: grants/tags, MagicDNS/HTTPS, Serve mapping; never Funnel | Separate Tailscale admin approval | Step 4 / G2 |
| Start Hub foreground | `hermes fleetwatch hub serve --foreground` | Process start (manual foreground only) | Step 5 / G3 |
| Mint invite | `hermes fleetwatch invite create --ttl 15m --node-key <install_id> --home <home_rel>` with `--invite-file`/stdin | Credential issuance | Step 6 / G3 |
| Node setup | `hermes fleetwatch setup --role node` (prints effective config; writes only after explicit "yes") | Node setup/join | Step 6 / G3 |
| Node join/pin | `hermes fleetwatch node join --hub https://<hub-fqdn>.<tailnet>.ts.net --invite-file <path>` | Join + fingerprint pin | Step 6 / G3 |
| Run node foreground | `hermes fleetwatch node run --foreground` | Process start | Step 6 / G3 |
| Allowlist export | `hermes fleetwatch export allow --board <slug> --profile <profile> [--kind task_detail]` | Allowlist/consumer scopes | Step 10 / G5 |
| Consumer token creation | Owner-generated at Hub with narrow scopes/rate limit; stored hashed; delivered per Q4 0600 file | Credential issuance | Step 10 / G5 |
| Revoke | `hermes fleetwatch hub revoke --credential <id>` or `--node-key <install_id> [--reason ...]` | Revocation/rotation | D5/drills |
| Rotate | Owner-initiated at Hub with 90-day cadence/24 h overlap | Revocation/rotation | separate approval |
| Contabo standalone bridge install/join | Independent env + standalone setup/join equivalent; no Hermes env change | Contabo host/install/invite/join/no-touch | Steps 11–12 / G6 |
| Service templates | launchd/systemd user unit — **not in M8** | Separate written approval | G8 (out of scope) |

**Prohibited in M5d/M8:** `hermes update`, Hermes reinstall/downgrade, gateway restart,
enabling Funnel / `tailscale funnel`, any Contabo Hermes env change, installing federation
into the plugin vendor tree, bypassing dependency consent (`--no-deps`), and any
write-to-`state.db`/`kanban.db` command.

### 4.3 Evidence capture handling

- Prefer redirecting already-redacted command output to an owner-local file rather than
  pasting terminal scrollback; check for secrets before saving/sharing.
- For JSON commands, save the full JSON only after confirming no token/key field is present;
  otherwise save a filtered subset with field names documented.
- Delete invite/token files after use; never place them in evidence directories.
- Run log/DB scans (D11) read-only; report counts and matched field names, not matched secret
  values.

---

## 5. Redaction rules for evidence

Apply these rules to every note, log excerpt, JSON capture, screenshot, and report fragment.

**Never collect or retain (hard prohibition):**

- Invite tokens, consumer tokens, bearer/Authorization headers, cookies, API keys, Tailscale
  auth keys, passwords, 2FA codes.
- Ed25519 private keys, key material, seed bytes, or key-file contents. (Public fingerprints
  and `node_key` / `home_rel` install identifiers are allowed where the plan calls for them.)
- Hermes `auth.json` or any credential store contents; credential anomalies come only from
  logs/error codes.
- Full `state.db`/`kanban.db` dumps, session transcripts, task bodies/messages, profile
  content, or other user data. Record schema names/versions and aggregate counts instead.
- Full command lines containing secrets; shell history containing tokens.

**Allowed (metadata-only):**

- Host label (`thinkpad`/`mac`/`contabo`), timestamps with timezone, command names/flags
  without secret arguments, exit codes, HTTP status/error codes, event names, counts,
  sizes/budgets, aggregate timings, contract/version numbers, public key fingerprints,
  non-sensitive Hub FQDN/basename, install identifiers `(node_key, home_rel)`, file modes,
  and schema column presence/names.

**Handling rules:**

- Redact partially or replace with stable placeholders such as `<REDACTED-TOKEN>`,
  `<REDACTED-KEY>`, `<PROFILE-1>`; never leave a prefix/suffix long enough to identify a
  secret.
- Evidence files are owner-owned, mode 0600 in owner-owned 0700 directories; store outside
  `plugin-data` and outside the Hermes config.
- Before sharing any evidence, run a secret-pattern scan (`Authorization`, `Bearer`,
  `invite`, `token`, `PRIVATE KEY`, `auth.json`, `tskey`, key-like hex/base64 strings,
  session/task body markers) and verify zero hits. If a hit occurs: do not paste it, stop
  the activity, mark evidence `NO-GO`, rotate/revoke the exposed credential with separate
  owner approval, and re-record clean evidence.
- Screenshots must exclude browser/admin-console tokens, URL tokens, auth headers, and full
  data content; crop to the relevant status/binding line and redact hostnames if sensitive.
- Keep evidence minimal: record what proves pass/fail, not everything observed.

---

## 6. Abort / rollback triggers

**Global rule:** on any trigger, stop at the current step, do not advance to the next host
or gate, record the trigger + timestamp + redacted evidence, and execute the per-step
rollback. Rollback removes/moves only files/directories newly created for FleetWatch; it
**never** deletes Hermes/Kanban databases, production data, Hub last-good history, or
backups. Hermes downgrade is unsupported (R3); backup/restore is the only Hermes rollback.
Any gateway restart is not part of M8 and requires separate approval with verified backup
and observed zero active work.

| ID | Trigger (observed) | Affected step | Required action | Rollback scope |
| --- | --- | --- | --- | --- |
| AB-01 | G0 not met: slices 3–6 incomplete/not reviewed, CI red, contract change unreviewed, Q/R unanswered, dirty/unknown commit, missing v1.0.7 compat fix | 0 (before any host) | NO-GO at G0; no host contact; fix prerequisites and re-run G0 | None (no state changed) |
| AB-02 | **T1:** bare `hermes-gateway.service` pinned to a named profile (#169136) | 1 (ThinkPad preflight) | NO-GO at G1; stop rollout; do not run update/multiplex migration | None (read-only) |
| AB-03 | Backup of Hermes profile state unverified; paths collide with existing data; insufficient disk; secrets exposed in notes/evidence | 1/3/8/11 | NO-GO at current gate; stop; clean evidence; obtain verified backup/clean paths | Read-only or remove only newly created empty FleetWatch dirs/config |
| AB-04 | Funnel active or node `funnel` attribute present; default allow-all unresolved; unapproved Tailscale admin change; backend exposed beyond `127.0.0.1`/tailnet IP | 4/5 | Stop; disable Serve mapping (`serve reset` equivalent, owner-run) / correct admin policy; revert bind/config; re-test | Remove new Serve mapping and M5 grants/tags only; stop Hub if running; do not alter unrelated policy |
| AB-05 | Hub bind is public/wrong interface, port conflict, or unexpected listener on a node | 5/6/9/12 | Stop process immediately; fix listen/config; re-verify `lsof` | Ctrl-C/stop FleetWatch process; remove new config if invalid; no Hermes changes |
| AB-06 | Fingerprint mismatch (`E_HUB_FINGERPRINT_MISMATCH`) or out-of-band fingerprint unverified; join fails | 6/9/12 | Do not answer "yes"; abort join; investigate Hub identity | Stop node; remove only new node config/identity; revoke credential if issued |
| AB-07 | Invite reused/expired/invalid handling fails; plaintext token/key in Hub DB, audit, or logs; key under `plugin-data` or wrong mode | 6/9/12 | Stop; delete local invite/token files; investigate; rotate/revoke with owner approval | Stop node; revoke credential; remove new FleetWatch config/identity; no Hermes state deletion |
| AB-08 | Serve 25 s long-poll cut short/buffered/fails, tight reconnect loop, or plaintext downgrade accepted | 7 | Pause rollout; do not assume a fixed proxy timeout; revisit transport with owner | Stop Hub/node foreground processes; no data deletion |
| AB-09 | Any write to Hermes/Kanban DB by FleetWatch; 18-tool regression; gateway PID/state changed; plugin tree changed; collector lock conflict/second collector | 2/6/9/10/12/13 | NO-GO; stop FleetWatch processes; preserve evidence; restore Hermes from verified backup only if Hermes data was corrupted (separate approval) | Stop FleetWatch only; remove new FleetWatch config/env; do not downgrade or delete Hermes data |
| AB-10 | Allowlist/no-oracle/redaction failure; data wider than allowlist; denied reveals existence; consumer widens node allowlist; non-opaque cursor; Hub stores full text/cache | 10/13 | NO-GO at G5/G7; clear allowlist back to empty; revoke consumer credential with owner approval; revert scope config | Clear node allowlist to empty; revoke consumer token; restart only FleetWatch foreground processes; let Hub summaries age out (24 h TTL) or owner removes Hub summary only |
| AB-11 | Any Contabo Hermes v1.0.x env change (update/install/plugin/service/gateway/Kanban write); schema/version mismatch unhandled; bridge not feasible without touching env | 11/12 | NO-GO at G6; stop immediately; record discrepancy; escalate to owner | Stop bridge; revoke credential at Hub; remove only new standalone bridge env/config/identity on Contabo; Hermes env stays byte-for-byte untouched |
| AB-12 | Revocation not immediate/terminal; stale/unreachable shown as `empty`; fail-open broken; queue unbounded; Hub restart loses state/accepts replay | 13 | NO-GO at G7; stop drills; preserve evidence; fix and re-run affected drills | Stop foreground processes as needed; revoke/re-enroll only with owner approval; no production data deletion |
| AB-13 | D11 secret/log scan finds any secret hit | any/13 | Immediate stop; do not paste value; mark NO-GO; rotate/revoke exposed credential with owner approval; re-record clean evidence | Per affected step rollback above; credential revocation with separate approval |
| AB-14 | Quiet window not observed (active kanban/delegations) before any restart-like action; unexpected gateway restart needed | 1/8/11/any | Do not proceed/restart; record active work; re-schedule; restart requires separate approval + verified backup + zero active work | None for read-only; no automatic restart |

**Rollback per step (summary):**

- Step 0: none (no state changed).
- Step 1/8/11: none (read-only); correct evidence redaction if needed.
- Step 2: remove only the newly created FleetWatch environment/checkout; Hermes config/profile untouched.
- Step 3: stop (nothing running); move/remove the **new** Hub config and empty new data dir only; no Hermes state deletion.
- Step 4: owner disables Serve mapping and removes only new M5 grants/tags; do not change unrelated tailnet policy.
- Step 5: Ctrl-C Hub; Hub state dir holds only new metadata; if port/bind wrong, stop and revert Step 3/4.
- Step 6/9/12: Ctrl-C node/bridge; revoke credential at Hub; remove only new node/bridge config + identity dir; mark invite unused/expired; no Hermes state deletion; Contabo Hermes env untouched.
- Step 7: stop foreground processes; fix/abort; no data deletion.
- Step 10: clear allowlist to empty; revoke consumer credential; restart only FleetWatch foreground processes (not Hermes gateway); no data deletion; summaries age out via 24 h TTL.
- Step 13: per-host rollback above; revoke/re-enroll only with owner approval; no production data deletion.
- Step 14 (deferred): unload/remove only the new FleetWatch unit if ever approved; revoke credentials if decommissioning.

---

## 7. Shortest path to real-host deployment

### 7.1 Minimum gates (no gate may be skipped or bundled)

| Gate | Minimum condition to pass | Blocks | Separate owner approval needed before the next step |
| --- | --- | --- | --- |
| **G0 — Entry** | M5c slices 3–6 merged/reviewed; CI green on exact commit; contract unchanged or properly bumped; Q1–Q5/R1–R5 recorded; plan + approval list approved; package/checksum identified; v1.0.7 compat fix present | Any host work (Step 1+) | Plan approval; release commit/package selection |
| **G1 — ThinkPad preflight** | All C1–C12/T1–T5 recorded; backup verified; T1 not bare-pinned to named profile; Funnel empty; paths/disk safe; no writes | Step 2 install | Read-only ThinkPad access; host connection + install approval |
| **G2 — Hub install/Tailscale setup** | Isolated env `doctor` ok; Hub config/paths/modes valid; Serve mapping correct; policy tests pass; Funnel empty; non-sensitive FQDN + CT acknowledged; no broad allow-all | Step 5/6 (Hub start + join) | Host install; Tailscale admin; Hub paths/listen mode/limits; process start |
| **G3 — ThinkPad Hub + colocated Node** | Hub foreground stable on loopback; 25 s Serve long-poll passes; ThinkPad node joins with pinned fingerprint; `^connected`; allowlist empty; no secrets; Hermes untouched; node no socket | Any Mac work (Step 8) | Invite/key issuance; join/fingerprint pin; process start; real-tailnet validation window |
| **G4 — Mac Node** | Mac preflight clean; no Hermes/gateway restart needed or done; node joins `^connected`; empty allowlist shows no data; 18 tools unchanged; no socket; audit clean | Step 10 allowlist pilot | Mac host access/install; invite/key issuance; join/fingerprint pin |
| **G5 — Mac allowlist pilot** | Owner-named board/profile + narrow consumer scope; summary-only works; no-oracle/redaction/paging/budgets pass; Hub stores no full text/cache | Step 11 Contabo preflight | Allowlist/consumer scope approval; consumer token issuance |
| **G6 — Contabo Node** | Owner-approved read-only preflight recorded first; no Contabo Hermes env change; standalone bridge joins `^connected`; real-schema read-only behavior verified; no socket; audit clean | Step 13 drills | Contabo read-only window; Contabo host/install/invite/join/no-touch approval |
| **G7 — Drills complete** | D1–D13 recorded PASS; revocation/re-enroll/outage/backup-restore verified; zero secret hits; Hermes unchanged proof; owner accepts operational state | M8 completion (Step 14 remains deferred) | Drill/revocation approval; honesty-safe validation window |
| **G8 — Later service templates** | Separate written approval with unit content, user-level only, rollback ready; gateway restart (if ever) separately approved with backup + zero active work | Not required for M8; out of scope | Separate written approval (not granted by this packet) |

### 7.2 Serial critical path (shortest compliant sequence)

`Step 0 (G0)` → `Step 1 ThinkPad preflight (G1)` → `Step 2 install FleetWatch env` →
`Step 3 Hub init/config` → `Step 4 Tailscale admin/Serve` → `Step 5 Hub foreground` →
`Step 6 ThinkPad node join` → `Step 7 25 s Serve acceptance (G3)` →
`Step 8 Mac preflight (G4)` → `Step 9 Mac install/join (G4)` →
`Step 10 Mac allowlist pilot (G5)` → `Step 11 Contabo preflight (G6)` →
`Step 12 Contabo bridge/join (G6)` → `Step 13 drills/verification (G7)`.

Per the rollout plan, one host is handled at a time: finish a host's step, record evidence,
pass its gate, then start the next host. The shortest path is therefore executing exactly
this order without skipping gates or adding optional work (e.g. no service templates, no
Hermes update, no Funnel).

### 7.3 Parallelizable steps (honest limits)

Because the plan requires one host at a time for host work, parallelism is limited to
non-host and owner-admin preparation. Anything touching another host or writing state still
waits for the prior gate and its own separate owner approval.

| Parallelizable work | Can overlap with | Conditions / limits | Separate owner approval needed? |
| --- | --- | --- | --- |
| Step 0 local release checks, CI verification, package/checksum, compatibility evidence, approval collection | Planning / waiting for owner answers | Local only; no host contact; must be complete before G0 | Plan approval + release selection (yes) |
| Drafting evidence templates, redaction scan scripts, and owner runbooks locally | Any preflight step (no host writes) | Must not capture/process secrets; docs only | No extra host approval (local docs) |
| Owner review of Tailscale admin policy/tags/grants in admin console (preparation only, no Apply) | Step 2 or Step 3 (after G1, while ThinkPad install/config proceeds) | No admin change applied until Tailscale admin approval; Serve target port must match Step 3 config; Funnel never enabled | **Yes — separate Tailscale admin approval** |
| Read-only preflight evidence preparation/checklists for Mac or Contabo | Between sessions, after prior gate, or owner-scheduled read-only window | Plan's one-host-at-a-time rule means actual Mac preflight starts after G3 and Contabo preflight after G5; do not run host checks in parallel with another host's write step unless owner explicitly relaxes that rule; **read-only only** | **Yes — read-only host access/window approval** |
| Owner approval collection for upcoming gates (each approval is independent; can be requested ahead) | Any earlier step | Approval must be explicit and recorded; requesting ahead does not authorize executing early; no bundling "continue" | **Yes — each listed approval is separate** |
| Local evidence redaction/scan review for completed step | Before/while preparing next gate (no host action) | Only redacted metadata; if secret hit, AB-13 stop applies immediately | No (local, but secret handling stops rollout) |
| Step 13 drill planning/scheduling across observed stale/unreachable windows | After G6 per plan | Drills themselves require all hosts joined and separate drill/revocation/validation-window approvals; observation windows for stale (90 s)/unreachable (180 s)/TTL (24 h) can span ≥2 sessions | **Yes — drill, revocation, validation-window approvals** |

### 7.4 Separate owner approvals required along the shortest path

Each item below is a distinct gate/approval (rollout plan §5); none may be delegated or
bundled with "continue":

1. **Real host connection / access** — ThinkPad read-only preflight (Step 1), ThinkPad
   install (Step 2), Mac read-only preflight (Step 8), Mac install (Step 9), Contabo
   read-only window (Step 11), Contabo bridge (Step 12). Even read-only preflight needs
   owner approval.
2. **Tailscale admin changes** — MagicDNS, HTTPS/CT acknowledgement, non-sensitive Hub name,
   grants/`tagOwners` + policy tests, device tags/auth keys, Serve config, Funnel
   verification (Step 4; Funnel must remain empty).
3. **Hub listen/TLS mode & paths** — Serve `127.0.0.1` vs direct-TLS tailnet IP, data/config
   dirs (R2), provisional numeric limits (Step 3).
4. **Credential / key issuance** — `invite create`, consumer token creation, `hub rotate`,
   key-storage path (Steps 6, 9, 10, 12 and drills).
5. **Node setup/join & fingerprint pin** — every node; manual join approval at Hub (R4
   default) (Steps 6, 9, 12).
6. **Service install / process start / restart** — foreground Hub/node/bridge start; any
   later launchd/systemd user unit; **any Hermes gateway restart** (not planned; would need
   backup + zero active work); tunnel-client restart; Hermes update (out of scope)
   (Steps 5, 6, 9, 12).
7. **Allowlist / consumer scopes** — board/profile export entries, detail-kind enablement,
   consumer scopes (R3 default empty; summary-only first) (Step 10).
8. **Revocation / rotation** — D5/D6 drills or real revocation/rotation (Step 13) with
   audit before/after.
9. **Honesty-safe validation window** — real-tailnet 25 s Serve poll, DERP measurement,
   cert/backup checks (R5) (Steps 4, 7, 13).
10. **Contabo touch** — any change beyond owner-approved read-only checks (Steps 11–12);
    given: do not touch existing v1.0.x env; no update/install/restart.
11. **Service templates (G8)** — separately approved later; **not part of M5d/M8**.

**Minimum gate shortcut check:** the shortest compliant path still requires G0 → G1 → G2 →
G3 → G4 → G5 → G6 → G7 in order, with the separate approvals above at their steps. The only
safe time savings are local/documented preparation and owner-admin/policy preparation
overlapping non-host steps; host write steps remain serial and gate-bound.
