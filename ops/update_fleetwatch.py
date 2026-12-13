#!/usr/bin/env python3
"""FleetWatch ops update helper (M3.3) — plan, run, validate, and roll back.

This is a first-class, standard-library-only operations artifact: it runs from a plain
checkout with only ``git`` and ``uv`` on ``PATH``. It imports exactly one first-party module,
``hermes_fleetwatch.core.redact`` (itself standard-library only), so journal lines and failure
details are scrubbed by the same redactor the server uses; it never imports the MCP server or
the ``mcp`` extra. When the package cannot be imported (a copied script, a moved checkout) the
redaction layer falls back to a full local mirror of the same rules instead of failing the
update.

Modes
-----
``--plan`` (default)
    Print the ordered steps and the exact commands they run, plus the branch ``--run`` would
    record. No side effects, no journal.
``--run``
    Record the checked-out branch and the pre-update commit, refuse a dirty checkout or a
    detached HEAD, ``git pull --ff-only``, ``uv sync --extra mcp --locked``, validate the MCP
    server (``--check`` plus an initialize + ``tools/list`` stdio probe), take the
    owner-gated tunnel step, probe connectivity, and append one JSON line to the update
    journal. A failing sync/check is rolled back to the recorded pre-update commit and the
    branch is re-attached, so the next ``--run`` can fast-forward again.
``--check-after``
    Run only the MCP tool validation against an existing checkout. Useful after a manual
    update or as a CI/liveness probe.
``--rollback``
    Restore a recorded pre-update commit (``--sha`` or the newest journal entry): abort on a
    dirty tree, check the commit out detached, move the local branch pointer back to it with
    ``git branch -f <branch> <sha>``, then ``git checkout <branch>`` so HEAD is attached and
    the checkout is immediately re-updatable. It never fetches, never pushes, never forces a
    remote branch, and never rewrites committed history.

Safety invariants
-----------------
* **No restart, ever.** ``--restart-service`` alone does nothing. It only *prints* the
  exact ``launchctl kickstart`` command when the environment also carries
  ``FLEETWATCH_OWNER_APPROVED=1``; the script still does not execute it. The tunnel client
  is shared production infrastructure and its restart is owner-operated.
* **No secrets.** The script never opens ``~/.hermes/auth.json``, any ``.env``, or a
  config's secret values. Anything it logs or journals is redacted: home directories
  become ``~``, PEM private-key blocks become ``[REDACTED:PEM]``, and credential-shaped
  strings become ``REDACTED``.
* **No destructive git.** A dirty checkout aborts before any pull and before any rollback.
  Nothing is discarded, stashed, reset or force-pushed; rollback only rewinds the local
  branch pointer to a commit that already exists.
* **Bounded failure handling.** The pre-update SHA and branch are captured before anything
  changes, so a failed sync/check can always return to ``git checkout <pre_sha>`` with an
  attached HEAD.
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
from typing import Any, Final, NoReturn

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
    "fleet_boards",
    "fleet_tasks",
    "fleet_task_detail",
    "fleet_task_comments",
    "fleet_task_events",
    "fleet_workers",
    "fleet_info",
)

#: Ordered plan. ``--run`` executes exactly these names in this order.
PLAN_STEPS: Final[tuple[tuple[str, str], ...]] = (
    (
        "record_pre_branch",
        "git -C <ops> symbolic-ref --quiet --short HEAD (the branch rollback re-attaches; "
        "a detached HEAD is refused here)",
    ),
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

#: Fallback rules, used only when ``hermes_fleetwatch.core.redact`` cannot be imported (a
#: copied script, or a host without this checkout). This is a FULL MIRROR of the shared
#: redactor's rule set — same markers, same ordering, PEM-first and fail-closed — so a
#: recovery tool scrubs exactly what the server scrubs (AKIA, JWT, Basic, URL userinfo and
#: ``key=value`` credentials included). Keep in sync with
#: ``src/hermes_fleetwatch/core/redact.py``: ``tests/test_ops_update.py`` pins equivalence
#: with a fixture table asserted against both implementations, so drift fails the suite.
_REDACTED: Final = "REDACTED"
_PEM_REDACTED: Final = "[REDACTED:PEM]"

_PEM_BLOCK_RE: Final = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE | re.DOTALL,
)
_PEM_UNTERMINATED_RE: Final = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*\Z", re.IGNORECASE | re.DOTALL
)
_TOKEN_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{15,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"),
)
_AUTH_SCHEME_RE: Final = re.compile(r"(?i)\b(bearer)\s+([A-Za-z0-9._~+/=-]{8,})")
_BASIC_AUTH_RE: Final = re.compile(
    r"(?i)\b(basic)\s+((?=[A-Za-z0-9._~+/=-]*[0-9+/=])[A-Za-z0-9._~+/=-]{8,})"
)
_URL_USERINFO_RE: Final = re.compile(
    r"(?i)\b(?P<scheme>[a-z][a-z0-9+.\-]*://)(?P<user>[^/\s:@]+):(?P<pass>[^/\s@]+)@"
)
_KV_RE: Final = re.compile(
    r"(?i)\b(?P<key>password|passwd|secret|token|api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret)\b(?P<quote>[\"']?)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s,;&\"'}]+)"
)


def _fallback_redact_text(text: str) -> str:
    """Mirror of ``core.redact.redact_text`` for when the package cannot be imported.

    Same rules and ordering as the shared redactor; see the keep-in-sync note above.
    """
    redacted = _PEM_BLOCK_RE.sub(_PEM_REDACTED, text)
    redacted = _PEM_UNTERMINATED_RE.sub(_PEM_REDACTED, redacted)
    for pattern in _TOKEN_PATTERNS:
        redacted = pattern.sub(_REDACTED, redacted)
    redacted = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} {_REDACTED}", redacted)
    redacted = _BASIC_AUTH_RE.sub(lambda m: f"{m.group(1)} {_REDACTED}", redacted)
    redacted = _URL_USERINFO_RE.sub(
        lambda m: f"{m.group('scheme')}{m.group('user')}:{_REDACTED}@", redacted
    )

    def _kv(match: re.Match[str]) -> str:
        key = match.group("key")
        quote = match.group("quote")
        sep = match.group("sep")
        value = match.group("value")
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            return f"{key}{quote}{sep}{value[0]}{_REDACTED}{value[0]}"
        return f"{key}{quote}{sep}{_REDACTED}"

    return _KV_RE.sub(_kv, redacted)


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

#: This checkout's package sources. ``ops/`` and ``src/`` are siblings, and the documented
#: invocation is ``uv run python ops/update_fleetwatch.py`` from the repository root, so a
#: relative bootstrap keeps the checkout's own redactor authoritative even when the package
#: is not installed into the active environment.
_SRC_DIR: Final = Path(__file__).resolve().parents[1] / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

_shared_redactor: Callable[[str], str] | None = None
_shared_redactor_probed = False


def _shared_redactor_or_none() -> Callable[[str], str] | None:
    """Return ``hermes_fleetwatch.core.redact.redact_text``, or None when unavailable.

    Using the shared redactor means the journal cannot drift from what the server emits.
    Only ``core.redact`` is imported — it is standard-library only, and the MCP server and
    the ``mcp`` extra are never loaded. A checkout where the package is absent (a copied
    script, a broken install) falls back to the local rules above so a recovery tool still
    works precisely when the package does not.
    """
    global _shared_redactor, _shared_redactor_probed
    if not _shared_redactor_probed:
        try:
            from hermes_fleetwatch.core.redact import redact_text
        except ImportError:
            _shared_redactor = None
        else:
            _shared_redactor = redact_text
        _shared_redactor_probed = True
    return _shared_redactor


def redact(text: str) -> str:
    """Scrub a home prefix and credential-shaped strings; safe to print or journal."""
    if not text:
        return text
    home = str(Path.home())
    out = text.replace(home, "~") if home and home != "/" else text
    shared = _shared_redactor_or_none()
    if shared is not None:
        return shared(out)
    return _fallback_redact_text(out)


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


def _valid_branch(name: str) -> bool:
    """A local branch name safe to pass to ``git branch -f`` (never looks like a flag)."""
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", name))


def _current_branch(ops: Path) -> str | None:
    """Return the checked-out branch name, or None when HEAD is detached."""
    proc = _git(ops, "symbolic-ref", "--quiet", "--short", "HEAD")
    if proc.returncode != 0:
        return None
    name = proc.stdout.strip()
    return name if _valid_branch(name) else None


def _require_branch(ops: Path) -> str:
    """Return the current branch or refuse with the recovery path for a detached HEAD."""
    branch = _current_branch(ops)
    if branch is None:
        raise StepError(
            "HEAD is detached (no checked-out branch), so git pull --ff-only cannot "
            "fast-forward; run --rollback to re-attach the recorded branch, or attach one "
            "yourself with `git switch <branch>` (or `git switch -c <branch> <sha>`) and "
            "re-run --run"
        )
    return branch


def _default_branch(ops: Path) -> str | None:
    """Fallback when HEAD is detached and the journal predates ``pre_branch``: origin/HEAD."""
    proc = _git(ops, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if proc.returncode != 0:
        return None
    name = proc.stdout.strip()
    if name.startswith("origin/"):
        name = name[len("origin/") :]
    return name if _valid_branch(name) else None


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


def _restart_step(requested: bool, env: Mapping[str, str], args: argparse.Namespace) -> StepResult:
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
    _human(args, "OWNER-APPROVED — this script will NOT execute the restart. Run it yourself:")
    _human(args, f"  {command}")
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


# --- human output --------------------------------------------------------------------


def _human(args: argparse.Namespace, text: str = "") -> None:
    """Human-facing line: stdout normally, stderr under --json.

    ``--json`` promises that stdout carries exactly one JSON document, so progress nudges,
    the owner-approved restart notice and result one-liners move to stderr instead.
    """
    print(text, file=sys.stderr if args.json else sys.stdout)


# --- journal -------------------------------------------------------------------------


def _journal_path(args: argparse.Namespace, ops: Path) -> Path:
    if args.journal:
        return Path(args.journal).expanduser()
    return ops / "ops" / "update-log.jsonl"


def _entry(
    ops: Path,
    *,
    pre_sha: str | None,
    pre_branch: str | None,
    post_sha: str | None,
    steps: Sequence[StepResult],
    result: str,
    rollback_sha: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": redact(str(ops)),
        "pre_sha": pre_sha,
        "pre_branch": pre_branch,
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


def _latest_anchor(path: Path) -> tuple[str | None, str | None]:
    """Newest journalled ``(pre_sha, pre_branch)``; branch is None for pre-detach entries."""
    if not path.is_file():
        return None, None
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
            branch = entry.get("pre_branch") if isinstance(entry, dict) else None
            return sha, branch if isinstance(branch, str) and _valid_branch(branch) else None
    return None, None


def _journal_branch(path: Path, sha: str) -> str | None:
    """Branch recorded next to ``sha`` in the journal, newest entry first."""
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
        if not isinstance(entry, dict) or entry.get("pre_sha") != sha:
            continue
        branch = entry.get("pre_branch")
        if isinstance(branch, str) and _valid_branch(branch):
            return branch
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
    branch = _current_branch(ops)
    if args.json:
        document = {
            "repo": redact(str(ops)),
            "journal": redact(str(journal)),
            "pre_branch": branch,
            "steps": [
                {"name": name, "description": description} for name, description in PLAN_STEPS
            ],
            "side_effects": False,
        }
        print(json.dumps(document, indent=2, sort_keys=True))
        _human(args, f"plan: {len(PLAN_STEPS)} steps, no side effects (journal untouched)")
        return EXIT_OK
    print("FleetWatch ops update plan (no side effects)")
    print(f"repo:    {redact(str(ops))}")
    print(f"journal: {redact(str(journal))}")
    if branch is None:
        print("branch:  (detached HEAD — --run refuses until a branch is attached)")
    else:
        print(f"branch:  {branch}")
    print("steps:")
    for index, (name, description) in enumerate(PLAN_STEPS, start=1):
        print(f"  {index}. {name}")
        print(f"     {description}")
    print("restart is double-gated and never executed by this script.")
    return EXIT_OK


def _print_summary(entry: Mapping[str, Any], *, args: argparse.Namespace, journal: Path) -> None:
    if args.json:
        print(json.dumps(entry, indent=2, sort_keys=True))
        _human(args, f"update result: {entry['result']} (journal: {redact(str(journal))})")
        return
    print(f"update result: {entry['result']}")
    print(f"pre_branch: {entry.get('pre_branch')}")
    print(f"pre_sha:  {entry['pre_sha']}")
    print(f"post_sha: {entry['post_sha']}")
    if entry.get("rollback_sha"):
        print(f"rollback_sha: {entry['rollback_sha']}")
    for step in entry["steps"]:
        reason = f" — {step['reason']}" if "reason" in step else ""
        print(f"  {step['status']:<8} {step['name']} ({step['duration_ms']} ms){reason}")
    print(f"journal: {redact(str(journal))}")


def _finalize(
    args: argparse.Namespace,
    ops: Path,
    journal: Path,
    steps: Sequence[StepResult],
    result: str,
    *,
    pre_sha: str | None,
    pre_branch: str | None = None,
    post_sha: str | None,
    rollback_sha: str | None = None,
    success: bool | None = None,
) -> int:
    entry = _entry(
        ops,
        pre_sha=pre_sha,
        pre_branch=pre_branch,
        post_sha=post_sha,
        steps=steps,
        result=result,
        rollback_sha=rollback_sha,
    )
    try:
        _append_journal(journal, entry)
    except OSError as exc:
        message = redact(str(exc))
        if args.json:
            print(json.dumps({"result": "failed", "error": f"could not write journal: {message}"}))
        print(f"update_fleetwatch: could not write journal: {message}", file=sys.stderr)
        return EXIT_FAILED
    _print_summary(entry, args=args, journal=journal)
    ok = (result == "ok") if success is None else success
    return EXIT_OK if ok else EXIT_FAILED


def _rollback(
    args: argparse.Namespace,
    ops: Path,
    journal: Path,
    target: str,
    branch: str,
    steps: list[StepResult],
) -> bool:
    """Rewind to ``target`` and re-attach ``branch`` so the checkout stays updatable.

    ``git checkout <sha>`` detaches HEAD; while detached, ``git branch -f <branch> <sha>``
    moves only the local branch pointer (no history rewrite, no remote force) and the final
    ``git checkout <branch>`` re-attaches it at ``target``. A dirty tree aborts first, so no
    local work is ever discarded.
    """
    clean = _timed(
        "rollback_check_clean",
        lambda: _ensure_clean(ops, journal),
        error_status="aborted",
    )
    steps.append(clean)
    if clean.status != "ok":
        return False

    checkout = _timed("rollback_checkout", lambda: _git_expect(ops, "checkout", target))
    steps.append(checkout)
    if checkout.status != "ok":
        return False

    moved = _timed("rollback_branch_move", lambda: _git_expect(ops, "branch", "-f", branch, target))
    steps.append(moved)
    if moved.status != "ok":
        return False

    reattach = _timed("rollback_reattach", lambda: _git_expect(ops, "checkout", branch))
    steps.append(reattach)
    if reattach.status != "ok":
        return False

    sync = _timed("rollback_sync", lambda: _uv_sync(ops, args.timeout), error_status="failed")
    steps.append(sync)
    return sync.status == "ok"


def cmd_run(args: argparse.Namespace) -> int:
    ops = Path(args.ops).expanduser().resolve()
    journal = _journal_path(args, ops)
    steps: list[StepResult] = []

    branch, branch_step = _timed_value("record_pre_branch", lambda: _require_branch(ops))
    steps.append(branch_step)
    if branch_step.status != "ok" or not isinstance(branch, str):
        # Detached HEAD: the message names --rollback and the manual re-attach commands.
        return _finalize(
            args,
            ops,
            journal,
            steps,
            "failed",
            pre_sha=None,
            pre_branch=None,
            post_sha=None,
        )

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
            pre_branch=branch,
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
            pre_branch=branch,
            post_sha=pre_sha,
        )

    pull = _timed("git_pull_ff_only", lambda: _git_expect(ops, "pull", "--ff-only"))
    steps.append(pull)
    if pull.status != "ok":
        changed = _head_or_none(ops) != pre_sha
        if changed:
            rolled = _rollback(args, ops, journal, pre_sha, branch, steps)
            return _finalize(
                args,
                ops,
                journal,
                steps,
                "rolled_back" if rolled else "rollback_failed",
                pre_sha=pre_sha,
                pre_branch=branch,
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
            pre_branch=branch,
            post_sha=pre_sha,
        )

    sync = _timed("uv_sync_locked", lambda: _uv_sync(ops, args.timeout))
    steps.append(sync)
    if sync.status != "ok":
        rolled = _rollback(args, ops, journal, pre_sha, branch, steps)
        return _finalize(
            args,
            ops,
            journal,
            steps,
            "rolled_back" if rolled else "rollback_failed",
            pre_sha=pre_sha,
            pre_branch=branch,
            post_sha=_head_or_none(ops),
            rollback_sha=pre_sha if rolled else None,
        )

    config = Path(args.config).expanduser().resolve()
    check = _timed("mcp_tool_validation", lambda: _mcp_validate(ops, config, args.timeout))
    steps.append(check)
    if check.status != "ok":
        rolled = _rollback(args, ops, journal, pre_sha, branch, steps)
        return _finalize(
            args,
            ops,
            journal,
            steps,
            "rolled_back" if rolled else "rollback_failed",
            pre_sha=pre_sha,
            pre_branch=branch,
            post_sha=_head_or_none(ops),
            rollback_sha=pre_sha if rolled else None,
        )

    steps.append(_restart_step(bool(args.restart_service), os.environ, args))

    started = time.monotonic()
    try:
        status, reason = _connectivity(config)
        steps.append(StepResult("connectivity_check", status, _elapsed_ms(started), reason))
    except StepError as exc:
        steps.append(StepResult("connectivity_check", "failed", _elapsed_ms(started), str(exc)))
        rolled = _rollback(args, ops, journal, pre_sha, branch, steps)
        return _finalize(
            args,
            ops,
            journal,
            steps,
            "rolled_back" if rolled else "rollback_failed",
            pre_sha=pre_sha,
            pre_branch=branch,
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
        pre_branch=branch,
        post_sha=_head_or_none(ops),
    )


def _head_or_none(ops: Path) -> str | None:
    try:
        return _git_head(ops)
    except StepError:
        return None


def _usage_document(message: str) -> dict[str, Any]:
    """The single JSON document a usage error emits on stdout under ``--json``.

    ``result`` matches the in-mode usage envelope; ``ok``/``error.code`` make the failure
    machine-readable without parsing prose (``E_USAGE`` mirrors the exit code's meaning).
    """
    return {
        "ok": False,
        "result": "usage_error",
        "error": {"code": "E_USAGE", "message": redact(message)},
    }


def _usage_error(args: argparse.Namespace, message: str) -> int:
    """Refuse without touching anything; stderr gets the human line even under --json."""
    text = redact(message)
    if args.json:
        print(json.dumps(_usage_document(message), indent=2, sort_keys=True))
    print(f"update_fleetwatch: {text}", file=sys.stderr)
    return EXIT_USAGE


def cmd_check_after(args: argparse.Namespace) -> int:
    ops = Path(args.ops).expanduser().resolve()
    config = Path(args.config).expanduser().resolve()
    step = _timed("mcp_tool_validation", lambda: _mcp_validate(ops, config, args.timeout))
    if args.json:
        print(json.dumps({"result": step.status, "step": step.as_dict()}, indent=2, sort_keys=True))
        _human(args, f"MCP tool validation: {step.status}")
    else:
        print(f"MCP tool validation: {step.status}")
        if step.reason:
            print(f"  {step.reason}")
    return EXIT_OK if step.status == "ok" else EXIT_FAILED


def cmd_rollback(args: argparse.Namespace) -> int:
    ops = Path(args.ops).expanduser().resolve()
    journal = _journal_path(args, ops)

    if args.sha:
        target = args.sha.strip()
        journal_branch = _journal_branch(journal, target)
    else:
        recorded, journal_branch = _latest_anchor(journal)
        target = (recorded or "").strip()
    if not target:
        return _usage_error(args, "no --sha and no pre_sha in the journal; refusing to guess")

    # Resolve the re-attach branch *before* detaching: a checkout we cannot re-attach must
    # be left exactly as it was.
    branch = _current_branch(ops) or journal_branch or _default_branch(ops)
    if branch is None:
        return _usage_error(
            args,
            "HEAD is detached and no branch could be determined; attach one with "
            f"`git switch -c <branch> {redact(target)}` (or `git switch <branch>`), "
            "then re-run --rollback",
        )

    before = _head_or_none(ops)
    steps: list[StepResult] = []
    rolled = _rollback(args, ops, journal, target, branch, steps)
    aborted = any(step.name == "rollback_check_clean" and step.status != "ok" for step in steps)
    result = "rolled_back" if rolled else ("aborted" if aborted else "rollback_failed")
    return _finalize(
        args,
        ops,
        journal,
        steps,
        result,
        pre_sha=before,
        pre_branch=branch,
        post_sha=_head_or_none(ops),
        rollback_sha=target if rolled else None,
        success=rolled,
    )


# --- CLI -----------------------------------------------------------------------------


class _UsageReportingParser(argparse.ArgumentParser):
    """Remember the last usage-error message so ``main`` can also emit it as JSON.

    argparse writes usage to stderr and raises ``SystemExit(2)``; under ``--json`` that left
    stdout empty and broke the "one JSON document" contract. ``main`` catches the exit, reads
    :attr:`last_error` and prints :func:`_usage_document` before returning the same code.
    """

    last_error: str | None = None

    def error(self, message: str) -> NoReturn:
        self.last_error = message
        super().error(message)


def build_parser() -> _UsageReportingParser:
    parser = _UsageReportingParser(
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
        help="restore --sha or the newest journal pre_sha, re-attach the pre_branch, then uv sync",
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


def _parse_exit(parser: _UsageReportingParser, exc: SystemExit, raw_args: Sequence[str]) -> int:
    """Preserve argparse's exit code; under ``--json`` also emit the one JSON document.

    ``--json`` promises stdout carries exactly one JSON document, so a parse-time or
    ``parser.error`` refusal (missing ``--config``, non-file ``--config``, non-directory
    ``--ops``) must still leave one document there, not an empty stdout.
    """
    code = exc.code if isinstance(exc.code, int) else EXIT_USAGE
    if code == EXIT_USAGE and "--json" in raw_args:
        message = parser.last_error or "invalid arguments"
        print(json.dumps(_usage_document(message), indent=2, sort_keys=True))
    return code


def main(argv: Sequence[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    try:
        args = parser.parse_args(raw_args)
        selected = [
            name
            for name in ("plan", "run", "check_after", "rollback")
            if getattr(args, name, False)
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
    except SystemExit as exc:
        return _parse_exit(parser, exc, raw_args)

    if mode == "plan":
        return cmd_plan(args)
    if mode == "check_after":
        return cmd_check_after(args)
    if mode == "rollback":
        return cmd_rollback(args)
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
