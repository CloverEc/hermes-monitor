# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **M1a — core engine.** A read-only, stdlib-only engine that every surface shares:
  - `core.sqlite_ro` — DESIGN §3.4 tier engine. Prefers a consistent
    `Connection.backup()` snapshot when a live `-shm` proves the DB is open; otherwise
    copies a small DB (`db` + `-wal` + `-shm`) in one traversal (at most one checkpoint
    behind) and never copies a large DB without a lock. `table_has`/`columns_of`
    feature-detect older schemas; `sweep_stale_temp_dirs` clears abandoned copies.
  - `core.config` — validated `Config`/`NodeConfig`/`PollCfg`/`ThresholdsCfg`/`JournalCfg`
    /`HttpCfg`/`RedactionCfg` dataclasses mirroring DESIGN §6.4, `from_mapping()` with
    field-path errors, `to_dict()`, and `load_json_file()`.
  - `core.kanban` — local board enumeration (default + named boards, `current`) and row
    reads for tasks/runs/events/comments, with DESIGN §3.2 envelopes per signal,
    unknown statuses passed through lowercased, and N3/N4 seed fields collected.
  - `core.nodes` — DESIGN §3.1 install identity (`install_id|hostname|version`), with a
    non-durable `unknown` fallback when `install_id` is missing or malformed.
  - `core.redact` — credential scrubbing for token shapes, bearer headers, and
    `password`/`secret`/`token` key-value or JSON pairs, recursively over payloads.
  - `core.snapshot` — `collect_local()` assembly with per-board envelopes, freshness,
    M1b gateway/profile placeholders, a secret-free `config_echo`, and 0/3/4 exit
    classification.
- `hermes-fleetwatch snapshot --config PATH | --homes PATH [--out FILE] [--json]`,
  refusing to assume an implicit `HERMES_HOME`.
- Tests: 131 total, covering all SQLite tiers (backup/ro/copy/unreachable), config
  validation, Kanban counts and feature detection, redaction parity, node identity,
  snapshot envelope discipline, and CLI exit codes.

### Changed

- README status now reads "M1 in progress (core engine)".

## [0.0.1] - 2026-12-09

### Added

- Repository bootstrap for `hermes-fleetwatch` (M0): MIT license, README with the
  full read-path disclosure, this changelog, and `pyproject.toml`.
- Standard-library-only package skeleton `hermes_fleetwatch` with the `core`
  envelope helper (`ENVELOPE_STATES`, `ERROR_CODES`, `envelope()`), placeholder
  collector modules, a placeholder MCP entry point, and a zipapp shim.
- `python -m zipapp src/hermes_fleetwatch -m shim:main` single-file build.
- Tests: core import guard (stdlib-only) and smoke/zipapp checks.
- GitHub Actions CI: lint (ruff + mypy), test matrix (Linux/macOS, Python
  3.11/3.12), zipapp build artifact, and a disabled SSH-rehearsal stub.

[Unreleased]: https://github.com/CloverEc/hermes-monitor/compare/v0.0.1...HEAD
[0.0.1]: https://github.com/CloverEc/hermes-monitor/releases/tag/v0.0.1
