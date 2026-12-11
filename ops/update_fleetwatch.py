#!/usr/bin/env python3
"""FleetWatch ops update helper (M3.3) — plan, run, validate, and roll back.

This is a first-class, standard-library-only operations artifact. It deliberately does not
import ``hermes_fleetwatch``: it must run from a plain checkout with only ``git`` and ``uv``
on ``PATH``, and it must never drag the package (or the ``mcp`` extra) into the process that
is deciding whether an update is safe.

Modes
-----
``--plan`` (default)
    Print the ordered steps and the exact commands they run. No side effects, no journal.
``--run``
    Record the pre-update commit, refuse a dirty checkout, ``git pull --ff-only``,
    ``uv sync --extra mcp --locked``, validate the MCP server (``--check`` plus an
    initialize + ``tools/list`` stdio probe), take the owner-gated tunnel step, probe
    connectivity, and append one JSON line to the update journal. A failing sync/check is
    rolled back to the recorded pre-update commit.
``--check-after``
    Run only the MCP tool validation against an existing checkout. Useful after a manual
    update or as a CI/liveness probe.
``--rollback``
    Restore a recorded pre-update commit (``--sha`` or the newest journal entry) with
    ``git checkout <sha>`` + ``uv sync --extra mcp --locked``. It never fetches, never
    forces, and never rewrites history.

Safety invariants
-----------------
* **No restart, ever.** ``--restart-service`` alone does nothing. It only *prints* the
  exact ``launchctl kickstart`` command when the environment also carries
  ``FLEETWATCH_OWNER_APPROVED=1``; the script still does not execute it. The tunnel client
  is shared production infrastructure and its restart is owner-operated.
* **No secrets.** The script never opens ``~/.hermes/auth.json``, any ``.env``, or a
  config's secret values. Anything it logs or journals is redacted: home directories
  become ``~`` and credential-shaped strings are scrubbed.
* **No destructive git.** A dirty checkout aborts before any pull. There is no
  ``reset --hard``, no ``fetch --force``, and no history rewrite anywhere in this file.
* **Bounded failure handling.** The pre-update SHA is captured before anything changes, so
  a failed sync/check can always return to ``git checkout <pre_sha>``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import selectors
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

EXIT_OK: Final = 0
EXIT_FAILED: Final = 1
EXIT_USAGE: Final = 2

#: The launchd label of the tunnel client. FleetWatch is the only service this script names.
TUNNEL_SERVICE_LABEL: Final = "sh.brew.tunnel-client"

#: Second half of the restart double gate. Both ``--restart-service`` and this env var are
#: required, and even then the command is printed, never executed.
OWNER_APPROVAL_ENV: Final = "FLEETWATCH_OWNER_APPROVED"

#: MCP protocol revision used by the stdio probe. The SDK negotiates down if needed.
PROTOCOL_VERSION: Final = "2024-11-05"

#: Default per-command / per-probe timeout in seconds.
DEFAULT_TIMEOUT_S: Final = 120.0

#: The published tool set (``hermes_fleetwatch.mcp_server.tools.TOOL_NAMES``). Duplicated on
#: purpose: this script must validate the *deployed* contract without importing the package.
#: ``tests/test_ops_update.py`` asserts the two lists stay identical.
EXPECTED_TOOLS: Final[tuple[str, ...]] = (
    "fleet_snapshot",
    "fleet_findings",
    "fleet_status",
    "fleet_sessions",
    "fleet_session_messages",
    "fleet_session_search",
    "fleet_session_relations",
    "fleet_usage",
    "fleet_agents",
    "fleet_providers",
    "fleet_provider_limits",
)

#: Ordered plan. ``--run`` executes exactly these names in this order.
PLAN_STEPS: Final[tuple[tuple[str, str], ...]] = (
    (
        "record_pre_sha",
        "git -C <ops> rev-parse HEAD (the rollback anchor; no side effects)",
    ),
    (
        "check_clean",
        "git -C <ops> status --porcelain (abort before any pull when non-empty)",
    ),
    ("git_pull_ff_only", "git -C <ops> pull --ff-only"),
    ("uv_sync_locked", "uv sync --extra mcp --locked (cwd=<ops>)"),
    (
        "mcp_tool_validation",
        "uv run -q --extra mcp hermes-fleetwatch-mcp --check --config <cfg>, "
        "then a stdio initialize + tools/list probe",
    ),
    (
        "tunnel_service_restart",
        "owner-gated: with --restart-service AND FLEETWATCH_OWNER_APPROVED=1 only the "
        "launchctl command is printed; it is never executed",
    ),
    (
        "connectivity_check",
        "TCP connect to http.host:http.port from <cfg> when http.enabled; skipped otherwise",
    ),
)

_SECRET_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"sk-[A-Za-z0-9_-]{6,}"), "[redacted-credential]"),
    (re.compile(r"ghp_[A-Za-z0-9]{6,}"), "[redacted-credential]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{6,}"), "[redacted-credential]"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]{6,}"), "[redacted-credential]"),
    (re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), "[redacted-credential]"),
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
        "[redacted-private-key]",
    ),
)


class StepError(RuntimeError):
    """A step failed with an operator-readable, secret-free reason."""


@dataclass
class StepResult:
    """One journal step: the required schema plus an optional scrubbed failure detail."""

    name: str
    status: str
    duration_ms: int
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "duration_ms": self.duration_ms,
        }
        if self.reason:
            item["reason"] = redact(self.reason)
        return item


# --- redaction -----------------------------------------------------------------------


def redact(text: str) -> str:
    """Scrub a home prefix and credential-shaped strings; safe to print or journal."""
    if not text:
        return text
    home = str(Path.home())
    out = text.replace(home, "~") if home and home != "/" else text
    for pattern, replacement in _SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def _scrub_detail(text: str, limit: int = 400) -> str:
    cleaned = redact(text.strip())
    return cleaned[-limit:] if cleaned else ""


# --- process helpers -----------------------------------------------------------------


def _run(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command without a shell; never inherit a caller's format-string surprises."""
    try:
        return subprocess.run(
            list(cmd),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StepError(f"could not run {cmd[0]}: {exc}") from exc


def _failure_detail(proc: subprocess.CompletedProcess[str]) -> str:
    text = proc.stderr.strip() or proc.stdout.strip()
    detail = _scrub_detail(text)
    return detail or f"exit status {proc.returncode}"


def _git(
    ops: Path, *args: str, timeout: float = DEFAULT_TIMEOUT_S
) -> subprocess.CompletedProcess[str]:
    return _run(["git", "-C", str(ops), *args], timeout=timeout)


def _git_expect(ops: Path, *args: str, timeout: float = DEFAULT_TIMEOUT_S) -> None:
    proc = _git(ops, *args, timeout=timeout)
    if proc.returncode != 0:
        raise StepError(f"git {' '.join(args)} failed: {_failure_detail(proc)}")


def _git_head(ops: Path) -> str:
    proc = _git(ops, "rev-parse", "HEAD")
    if proc.returncode != 0:
        raise StepError(f"cannot read HEAD: {_failure_detail(proc)}")
    sha = proc.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise StepError(f"unexpected HEAD value: {redact(sha)!r}")
    return sha


def _ensure_clean(ops: Path, journal: Path | None = None) -> None:
    proc = _git(ops, "status", "--porcelain", "--untracked-files=all")
    if proc.returncode != 0:
        raise StepError(f"git status failed: {_failure_detail(proc)}")
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    # The journal is this script's own artifact. An untracked journal must not make the
    # *next* update abort; any other change (including a tracked journal edit) still does.
    if journal is not None:
        try:
            rel = journal.resolve().relative_to(ops.resolve()).as_posix()
        except ValueError:
            rel = ""
        if rel:
            lines = [line for line in lines if line != f"?? {rel}"]
    if lines:
        raise StepError(f"working tree is dirty; aborting before any pull ({redact(lines[0])})")


def _uv_sync(ops: Path, timeout: float) -> None:
    proc = _run(["uv", "sync", "--extra", "mcp", "--locked"], cwd=ops, timeout=timeout)
    if proc.returncode != 0:
        raise StepError(f"uv sync failed: {_failure_detail(proc)}")


# --- MCP validation ------------------------------------------------------------------


def _assert_tool_inventory(names: Sequence[str]) -> None:
    got = set(names)
    expected = set(EXPECTED_TOOLS)
    if len(names) != len(EXPECTED_TOOLS) or got != expected:
        missing = sorted(expected - got)
        extra = sorted(got - expected)
        raise StepError(
            "tool inventory mismatch: "
            f"expected {len(EXPECTED_TOOLS)}, got {len(names)}; "
            f"missing={missing} extra={extra}"
        )


def _mcp_check_json(ops: Path, config: Path, timeout: float) -> list[str]:
    proc = _run(
        [
            "uv",
            "run",
            "-q",
            "--extra",
            "mcp",
            "hermes-fleetwatch-mcp",
            "--check",
            "--config",
            str(config),
        ],
        cwd=ops,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise StepError(f"MCP --check failed: {_failure_detail(proc)}")
    try:
        summary = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise StepError(f"MCP --check did not emit JSON: {_scrub_detail(proc.stdout)}") from exc
    tools = summary.get("tools") if isinstance(summary, dict) else None
    if not isinstance(tools, list) or not all(isinstance(item, str) for item in tools):
        raise StepError("MCP --check summary has no string tool list")
    _assert_tool_inventory(tools)
    return tools


def _send(proc: subprocess.Popen[bytes], message: Mapping[str, Any]) -> None:
    assert proc.stdin is not None
    try:
        proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        proc.stdin.flush()
    except (BrokenPipeError, OSError) as exc:
        raise StepError(f"MCP stdio probe could not write: {exc}") from exc


class _StdioReader:
    """Newline-delimited JSON-RPC reader over the raw pipe (no text-layer prefetch)."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._buffer = b""
        self._selector = selectors.DefaultSelector()
        self._selector.register(stream, selectors.EVENT_READ)

    def close(self) -> None:
        self._selector.close()

    def response(self, wanted_id: int, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            while b"\n" in self._buffer:
                raw, self._buffer = self._buffer.split(b"\n", 1)
                line = raw.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line.decode("utf-8", "replace"))
                except json.JSONDecodeError:
                    continue
                if isinstance(message, dict) and message.get("id") == wanted_id:
                    return message
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise StepError(f"timed out waiting for MCP response id={wanted_id}")
            if not self._selector.select(remaining):
                raise StepError(f"timed out waiting for MCP response id={wanted_id}")
            chunk = os.read(self._stream.fileno(), 65536)
            if not chunk:
                raise StepError("MCP server closed stdout before answering")
            self._buffer += chunk


def _stop(proc: subprocess.Popen[bytes]) -> None:
    if proc.stdin is not None and not proc.stdin.closed:
        try:
            proc.stdin.close()
        except OSError:
            pass
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass


def _mcp_stdio_tools(ops: Path, config: Path, timeout: float) -> list[str]:
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as errfile:
        try:
            proc = subprocess.Popen(
                [
                    "uv",
                    "run",
                    "-q",
                    "--extra",
                    "mcp",
                    "hermes-fleetwatch-mcp",
                    "--config",
                    str(config),
                ],
                cwd=str(ops),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errfile,
                bufsize=0,
            )
        except OSError as exc:
            raise StepError(f"could not start MCP stdio probe: {exc}") from exc
        assert proc.stdout is not None
        reader = _StdioReader(proc.stdout)
        try:
            _send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {
                            "name": "hermes-fleetwatch-ops-check",
                            "version": "1",
                        },
                    },
                },
            )
            init = reader.response(1, timeout)
            if "result" not in init:
                raise StepError(f"MCP initialize returned an error: {_error_text(init)}")
            _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            listing = reader.response(2, timeout)
            result = listing.get("result")
            if not isinstance(result, dict):
                raise StepError(f"MCP tools/list returned an error: {_error_text(listing)}")
            tools = result.get("tools")
            if not isinstance(tools, list):
                raise StepError("MCP tools/list has no tools array")
            names = [item.get("name") for item in tools if isinstance(item, dict)]
            typed_names: list[str] = []
            for name in names:
                if not isinstance(name, str):
                    raise StepError("MCP tools/list returned a tool without a string name")
                typed_names.append(name)
            _assert_tool_inventory(typed_names)
            return typed_names
        except StepError as exc:
            _stop(proc)
            errfile.seek(0)
            detail = _scrub_detail(errfile.read())
            if detail:
                raise StepError(f"{exc}; stderr: {detail}") from exc
            raise
        finally:
            reader.close()
            _stop(proc)


def _error_text(message: Mapping[str, Any]) -> str:
    error = message.get("error")
    return _scrub_detail(json.dumps(error, sort_keys=True) if error else "no result")


def _mcp_validate(ops: Path, config: Path, timeout: float) -> None:
    _mcp_check_json(ops, config, timeout)
    _mcp_stdio_tools(ops, config, timeout)


# --- owner-gated tunnel step and connectivity ----------------------------------------


def _restart_step(requested: bool, env: Mapping[str, str]) -> StepResult:
    """Never executes a restart. Prints the command only behind the double gate."""
    started = time.monotonic()
    if not requested:
        return StepResult(
            "tunnel_service_restart",
            "skipped",
            _elapsed_ms(started),
            "not requested; pass --restart-service (owner approval is still required)",
        )
    if env.get(OWNER_APPROVAL_ENV) != "1":
        return StepResult(
            "tunnel_service_restart",
            "refused",
            _elapsed_ms(started),
            f"refusing: {OWNER_APPROVAL_ENV}=1 is required to print the restart command",
        )
    command = f"launchctl kickstart -k gui/{os.getuid()}/{TUNNEL_SERVICE_LABEL}"
    print("OWNER-APPROVED — this script will NOT execute the restart. Run it yourself:")
    print(f"  {command}")
    return StepResult(
        "tunnel_service_restart",
        "approved",
        _elapsed_ms(started),
        "command printed only; the shared tunnel client stays owner-operated",
    )


def _connectivity(config: Path) -> tuple[str, str | None]:
    """Probe the configured HTTP listener when there is one; skip honestly otherwise."""
    try:
        document = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return "skipped", f"config is not readable JSON ({type(exc).__name__}); probe skipped"
    http = document.get("http") if isinstance(document, dict) else None
    if not isinstance(http, dict) or not http.get("enabled"):
        return "skipped", "http transport is not enabled; the stdio probe validated the server"
    port = http.get("port")
    if not isinstance(port, int):
        return "skipped", "http.port is not an integer; probe skipped"
    host = str(http.get("host") or "127.0.0.1")
    target = "127.0.0.1" if host in {"", "0.0.0.0"} else ("::1" if host == "::" else host)
    try:
        with socket.create_connection((target, port), timeout=3.0):
            return "ok", f"tcp connect to {target}:{port} succeeded"
    except OSError as exc:
        raise StepError(f"tcp connect to {target}:{port} failed: {exc}") from exc


# --- journal -------------------------------------------------------------------------


def _journal_path(args: argparse.Namespace, ops: Path) -> Path:
    if args.journal:
        return Path(args.journal).expanduser()
    return ops / "ops" / "update-log.jsonl"


def _entry(
    ops: Path,
    *,
    pre_sha: str | None,
    post_sha: str | None,
    steps: Sequence[StepResult],
    result: str,
    rollback_sha: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": redact(str(ops)),
        "pre_sha": pre_sha,
        "post_sha": post_sha,
        "steps": [step.as_dict() for step in steps],
        "result": result,
    }
    if rollback_sha:
        entry["rollback_sha"] = rollback_sha
    return entry


def _append_journal(path: Path, entry: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, sort_keys=True, separators=(",", ":"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _latest_pre_sha(path: Path) -> str | None:
    if not path.is_file():
        return None
    for line in reversed(path.read_text(encoding="utf-8").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        sha = entry.get("pre_sha") if isinstance(entry, dict) else None
        if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{7,40}", sha):
            return sha
    return None


# --- step timing ---------------------------------------------------------------------


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _timed(name: str, action: Callable[[], Any], *, error_status: str = "failed") -> StepResult:
    started = time.monotonic()
    try:
        action()
    except StepError as exc:
        return StepResult(name, error_status, _elapsed_ms(started), str(exc))
    return StepResult(name, "ok", _elapsed_ms(started))


def _timed_value(
    name: str, action: Callable[[], Any], *, error_status: str = "failed"
) -> tuple[Any, StepResult]:
    started = time.monotonic()
    try:
        value = action()
    except StepError as exc:
        return None, StepResult(name, error_status, _elapsed_ms(started), str(exc))
    return value, StepResult(name, "ok", _elapsed_ms(started))


# --- modes ---------------------------------------------------------------------------


def cmd_plan(args: argparse.Namespace) -> int:
    ops = Path(args.ops).expanduser()
    journal = _journal_path(args, ops)
    if args.json:
        document = {
            "repo": redact(str(ops)),
            "journal": redact(str(journal)),
            "steps": [
                {"name": name, "description": description} for name, description in PLAN_STEPS
            ],
            "side_effects": False,
        }
        print(json.dumps(document, indent=2, sort_keys=True))
        return EXIT_OK
    print("FleetWatch ops update plan (no side effects)")
    print(f"repo:    {redact(str(ops))}")
    print(f"journal: {redact(str(journal))}")
    print("steps:")
    for index, (name, description) in enumerate(PLAN_STEPS, start=1):
        print(f"  {index}. {name}")
        print(f"     {description}")
    print("restart is double-gated and never executed by this script.")
    return EXIT_OK


def _print_summary(entry: Mapping[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(entry, indent=2, sort_keys=True))
        return
    print(f"update result: {entry['result']}")
    print(f"pre_sha:  {entry['pre_sha']}")
    print(f"post_sha: {entry['post_sha']}")
    if entry.get("rollback_sha"):
        print(f"rollback_sha: {entry['rollback_sha']}")
    for step in entry["steps"]:
        reason = f" — {step['reason']}" if "reason" in step else ""
        print(f"  {step['status']:<8} {step['name']} ({step['duration_ms']} ms){reason}")


def _finalize(
    args: argparse.Namespace,
    ops: Path,
    journal: Path,
    steps: Sequence[StepResult],
    result: str,
    *,
    pre_sha: str | None,
    post_sha: str | None,
    rollback_sha: str | None = None,
    success: bool | None = None,
) -> int:
    entry = _entry(
        ops,
        pre_sha=pre_sha,
        post_sha=post_sha,
        steps=steps,
        result=result,
        rollback_sha=rollback_sha,
    )
    try:
        _append_journal(journal, entry)
    except OSError as exc:
        print(f"update_fleetwatch: could not write journal: {redact(str(exc))}", file=sys.stderr)
        return EXIT_FAILED
    _print_summary(entry, as_json=bool(args.json))
    if not args.json:
        print(f"journal: {redact(str(journal))}")
    ok = (result == "ok") if success is None else success
    return EXIT_OK if ok else EXIT_FAILED


def _rollback(args: argparse.Namespace, ops: Path, pre_sha: str, steps: list[StepResult]) -> bool:
    checkout = _timed("rollback_checkout", lambda: _git_expect(ops, "checkout", pre_sha))
    steps.append(checkout)
    sync = _timed("rollback_sync", lambda: _uv_sync(ops, args.timeout), error_status="failed")
    steps.append(sync)
    return checkout.status == "ok" and sync.status == "ok"


def cmd_run(args: argparse.Namespace) -> int:
    ops = Path(args.ops).expanduser().resolve()
    journal = _journal_path(args, ops)
    steps: list[StepResult] = []

    pre_sha, pre_step = _timed_value("record_pre_sha", lambda: _git_head(ops))
    steps.append(pre_step)
    if pre_step.status != "ok" or not isinstance(pre_sha, str):
        return _finalize(
            args,
            ops,
            journal,
            steps,
            "failed",
            pre_sha=None,
            post_sha=None,
        )

    clean = _timed("check_clean", lambda: _ensure_clean(ops, journal), error_status="aborted")
    steps.append(clean)
    if clean.status != "ok":
        # The exact ABORT reason is in ``clean.reason`` and is journalled secret-free.
        return _finalize(
            args,
            ops,
            journal,
            steps,
            "aborted",
            pre_sha=pre_sha,
            post_sha=pre_sha,
        )

    pull = _timed("git_pull_ff_only", lambda: _git_expect(ops, "pull", "--ff-only"))
    steps.append(pull)
    if pull.status != "ok":
        changed = _head_or_none(ops) != pre_sha
        if changed:
            rolled = _rollback(args, ops, pre_sha, steps)
            return _finalize(
                args,
                ops,
                journal,
                steps,
                "rolled_back" if rolled else "rollback_failed",
                pre_sha=pre_sha,
                post_sha=_head_or_none(ops),
                rollback_sha=pre_sha if rolled else None,
            )
        return _finalize(
            args,
            ops,
            journal,
            steps,
            "failed",
            pre_sha=pre_sha,
            post_sha=pre_sha,
        )

    sync = _timed("uv_sync_locked", lambda: _uv_sync(ops, args.timeout))
    steps.append(sync)
    if sync.status != "ok":
        rolled = _rollback(args, ops, pre_sha, steps)
        return _finalize(
            args,
            ops,
            journal,
            steps,
            "rolled_back" if rolled else "rollback_failed",
            pre_sha=pre_sha,
            post_sha=_head_or_none(ops),
            rollback_sha=pre_sha if rolled else None,
        )

    config = Path(args.config).expanduser().resolve()
    check = _timed("mcp_tool_validation", lambda: _mcp_validate(ops, config, args.timeout))
    steps.append(check)
    if check.status != "ok":
        rolled = _rollback(args, ops, pre_sha, steps)
        return _finalize(
            args,
            ops,
            journal,
            steps,
            "rolled_back" if rolled else "rollback_failed",
            pre_sha=pre_sha,
            post_sha=_head_or_none(ops),
            rollback_sha=pre_sha if rolled else None,
        )

    steps.append(_restart_step(bool(args.restart_service), os.environ))

    started = time.monotonic()
    try:
        status, reason = _connectivity(config)
        steps.append(StepResult("connectivity_check", status, _elapsed_ms(started), reason))
    except StepError as exc:
        steps.append(StepResult("connectivity_check", "failed", _elapsed_ms(started), str(exc)))
        rolled = _rollback(args, ops, pre_sha, steps)
        return _finalize(
            args,
            ops,
            journal,
            steps,
            "rolled_back" if rolled else "rollback_failed",
            pre_sha=pre_sha,
            post_sha=_head_or_none(ops),
            rollback_sha=pre_sha if rolled else None,
        )

    return _finalize(
        args,
        ops,
        journal,
        steps,
        "ok",
        pre_sha=pre_sha,
        post_sha=_head_or_none(ops),
    )


def _head_or_none(ops: Path) -> str | None:
    try:
        return _git_head(ops)
    except StepError:
        return None


def cmd_check_after(args: argparse.Namespace) -> int:
    ops = Path(args.ops).expanduser().resolve()
    config = Path(args.config).expanduser().resolve()
    step = _timed("mcp_tool_validation", lambda: _mcp_validate(ops, config, args.timeout))
    if args.json:
        print(json.dumps({"result": step.status, "step": step.as_dict()}, indent=2, sort_keys=True))
    else:
        print(f"MCP tool validation: {step.status}")
        if step.reason:
            print(f"  {step.reason}")
    return EXIT_OK if step.status == "ok" else EXIT_FAILED


def cmd_rollback(args: argparse.Namespace) -> int:
    ops = Path(args.ops).expanduser().resolve()
    journal = _journal_path(args, ops)
    target = (args.sha or _latest_pre_sha(journal) or "").strip()
    if not target:
        print(
            "update_fleetwatch: no --sha and no pre_sha in the journal; refusing to guess",
            file=sys.stderr,
        )
        return EXIT_USAGE
    pre_sha = _head_or_none(ops)
    steps: list[StepResult] = []
    rolled = _rollback(args, ops, target, steps)
    result = "rolled_back" if rolled else "rollback_failed"
    return _finalize(
        args,
        ops,
        journal,
        steps,
        result,
        pre_sha=pre_sha,
        post_sha=_head_or_none(ops),
        rollback_sha=target if rolled else None,
        success=rolled,
    )


# --- CLI -----------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="update_fleetwatch.py",
        description=(
            "Plan, run, validate, or roll back a FleetWatch ops update. The default is --plan "
            "(no side effects). Restarts are owner-gated and never executed."
        ),
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--plan", action="store_true", help="print ordered steps (default)")
    modes.add_argument("--run", action="store_true", help="execute the update and journal it")
    modes.add_argument(
        "--check-after",
        action="store_true",
        help="validate MCP --check plus the initialize/tools/list stdio probe",
    )
    modes.add_argument(
        "--rollback",
        action="store_true",
        help="restore --sha or the newest journal pre_sha, then uv sync --locked",
    )
    parser.add_argument(
        "--ops",
        default=str(Path(__file__).resolve().parents[1]),
        help="ops checkout to update (default: this script's repository root)",
    )
    parser.add_argument(
        "--config",
        help="FleetWatch config for MCP validation/connectivity (required by --run/--check-after)",
    )
    parser.add_argument(
        "--journal",
        help="update journal path (default: <ops>/ops/update-log.jsonl)",
    )
    parser.add_argument("--sha", help="target commit for --rollback (default: newest pre_sha)")
    parser.add_argument(
        "--restart-service",
        action="store_true",
        help=(
            "request the tunnel restart step; still prints only, and still needs "
            f"{OWNER_APPROVAL_ENV}=1"
        ),
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"per-command/probe timeout in seconds (default: {DEFAULT_TIMEOUT_S:g})",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    selected = [
        name for name in ("plan", "run", "check_after", "rollback") if getattr(args, name, False)
    ]
    if len(selected) > 1:  # argparse's group already prevents this, kept for embedders
        parser.error("pick exactly one mode")
    mode = selected[0] if selected else "plan"

    if mode in {"run", "check_after"} and not args.config:
        parser.error(f"--{mode.replace('_', '-')} requires --config PATH")
    if mode in {"run", "check_after"} and not Path(args.config).expanduser().is_file():
        parser.error(f"--config is not a file: {redact(args.config)}")
    if mode in {"run", "check_after", "rollback"} and not Path(args.ops).expanduser().is_dir():
        parser.error(f"--ops is not a directory: {redact(args.ops)}")

    if mode == "plan":
        return cmd_plan(args)
    if mode == "check_after":
        return cmd_check_after(args)
    if mode == "rollback":
        return cmd_rollback(args)
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
