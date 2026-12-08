# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

Nothing yet.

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
