"""Invariant 1, enforced statically (DESIGN §9.2, RV-M1 R-B1-1 / R-B1-2).

fleetwatch claims three things about itself: it never signals a process, it never
mutates the filesystem except for its own scratch copies, and the only external
commands it runs are ``ps`` and read-only ``git`` plumbing. Until now those claims
lived in prose and in one runtime check; CI asserted none of them.

This module walks the AST of every shipped module and fails the build on a
violation. It is deliberately syntactic: a reviewer can read a rule and see exactly
what it forbids.

Per-file allowlist (each entry is a deliberate exception, not a hole):

* ``core/sqlite_ro.py`` — owns the disposable scratch copies: it may ``rmtree`` its
  own temp dirs and ``mkdir`` them. It must never touch anything outside ``tmp_root``.
* ``core/snapshot.py`` — may ``mkdir`` the scratch root it was handed.
* ``__main__.py`` — the *only* writer of user-visible bytes: ``--out``.
* ``core/logs.py`` — may mention logger-name prefixes such as ``hermes_cli``. Those
  are strings matched against log records, never argv to spawn.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "hermes_fleetwatch"
CORE = SRC / "core"

#: Files allowed to delete/rename their own scratch state.
DESTRUCTIVE_ALLOWLIST = {"core/sqlite_ro.py"}
#: Files allowed to create directories (scratch roots only).
MKDIR_ALLOWLIST = {"core/sqlite_ro.py", "core/snapshot.py"}
#: Files allowed to write user-visible bytes.
WRITE_ALLOWLIST = {"__main__.py"}
#: Files allowed to name Hermes CLI-ish identifiers for log matching.
CLI_STRING_ALLOWLIST = {"core/logs.py"}

DESTRUCTIVE_CALLS = {
    "os.remove",
    "os.unlink",
    "os.rename",
    "os.replace",
    "os.killpg",
    "os.system",
    "os.popen",
    "shutil.rmtree",
    "shutil.move",
    "shutil.copytree",
}
FORBIDDEN_IMPORTS = {"signal", "kill", "killpg", "SIGKILL", "SIGTERM", "SIGINT"}
FORBIDDEN_ATTRS = {
    "system",
    "popen",
    "spawn",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
    "execv",
    "execve",
    "execvp",
    "execvpe",
    "execl",
    "execle",
    "execlp",
    "execlpe",
    "posix_spawn",
    "posix_spawnp",
}
#: Mode characters that open a file for writing (``r+`` included).
WRITE_MODE_CHARS = set("wax+")
#: ``os.open`` flag names that permit mutation.
WRITE_OPEN_FLAGS = {"O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND"}


def _modules() -> list[tuple[str, ast.Module]]:
    out: list[tuple[str, ast.Module]] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        out.append((rel, ast.parse(path.read_text(encoding="utf-8"), filename=rel)))
    return out


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        base = func.value
        if isinstance(base, ast.Name):
            return f"{base.id}.{func.attr}"
        if isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name):
            return f"{base.value.id}.{base.attr}.{func.attr}"
        return f".{func.attr}"
    if isinstance(func, ast.Name):
        return func.id
    return None


def test_sweep_covers_the_package() -> None:
    modules = _modules()
    assert len(modules) >= 20, f"AST sweep saw only {len(modules)} modules"


def test_os_kill_is_probe_only() -> None:
    """Every ``os.kill`` must be ``os.kill(pid, 0)`` — signal 0 sends nothing."""
    offenders: list[str] = []
    for rel, tree in _modules():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) == "os.kill":
                ok = (
                    len(node.args) == 2
                    and not node.keywords
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == 0
                    and not isinstance(node.args[1].value, bool)
                )
                if not ok:
                    offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, f"os.kill with a real signal at {offenders}"


def test_signal_module_is_never_imported() -> None:
    offenders: list[str] = []
    for rel, tree in _modules():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in {"signal"} or alias.name in FORBIDDEN_IMPORTS:
                        offenders.append(f"{rel}:{node.lineno} {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".")[0] == "signal":
                    offenders.append(f"{rel}:{node.lineno} from {node.module}")
                for alias in node.names:
                    if alias.name in FORBIDDEN_IMPORTS:
                        offenders.append(f"{rel}:{node.lineno} {alias.name}")
    assert not offenders, f"signal handling imported at {offenders}"


def test_no_destructive_calls_outside_the_allowlist() -> None:
    offenders: list[str] = []
    for rel, tree in _modules():
        if rel in DESTRUCTIVE_ALLOWLIST:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _call_name(node) or ""
                if name in DESTRUCTIVE_CALLS or name.rsplit(".", 1)[-1] in FORBIDDEN_ATTRS:
                    offenders.append(f"{rel}:{node.lineno} {name}")
    assert not offenders, f"destructive call outside allowlist: {offenders}"


def test_no_writes_outside_main() -> None:
    """``Path.write_text`` / ``unlink`` / ``mkdir`` are writes; core may only use scratch."""
    offenders: list[str] = []
    for rel, tree in _modules():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node) or ""
            method = name.rsplit(".", 1)[-1]
            if method in {"write_text", "write_bytes", "touch", "chmod", "lchmod"}:
                if rel not in WRITE_ALLOWLIST:
                    offenders.append(f"{rel}:{node.lineno} {name}")
            elif method == "mkdir" and rel not in MKDIR_ALLOWLIST:
                offenders.append(f"{rel}:{node.lineno} {name}")
    assert not offenders, f"write outside allowlist: {offenders}"


def _const_mode(node: ast.Call, index: int) -> str | None:
    mode: ast.expr | None = node.args[index] if len(node.args) > index else None
    for keyword in node.keywords:
        if keyword.arg == "mode":
            mode = keyword.value
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return mode.value
    return None


def test_no_open_for_writing_outside_main() -> None:
    """Builtin ``open`` and ``Path.open`` must not request a write mode outside __main__."""
    offenders: list[str] = []
    for rel, tree in _modules():
        if rel in WRITE_ALLOWLIST:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node) or ""
            mode: str | None = None
            if name == "open":
                mode = _const_mode(node, 1)
            elif name.endswith(".open"):
                mode = _const_mode(node, 0)
            else:
                continue
            if mode and WRITE_MODE_CHARS & set(mode):
                offenders.append(f"{rel}:{node.lineno} {name}(mode={mode!r})")
    assert not offenders, f"write-mode open outside allowlist: {offenders}"


def test_no_os_open_write_flags_outside_main() -> None:
    offenders: list[str] = []
    for rel, tree in _modules():
        if rel in WRITE_ALLOWLIST:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node) or ""
            if name != "os.open":
                continue
            flag_node: ast.expr | None = node.args[1] if len(node.args) > 1 else None
            for keyword in node.keywords:
                if keyword.arg == "flags":
                    flag_node = keyword.value
            if flag_node is None:
                continue
            rendered = ast.unparse(flag_node)
            if any(flag in rendered for flag in WRITE_OPEN_FLAGS):
                offenders.append(f"{rel}:{node.lineno} os.open(flags={rendered})")
    assert not offenders, f"os.open with write flags outside allowlist: {offenders}"


def test_no_exec_or_spawn_family() -> None:
    offenders: list[str] = []
    for rel, tree in _modules():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _call_name(node) or ""
                if name.startswith(("os.exec", "os.spawn", "os.posix_spawn")):
                    offenders.append(f"{rel}:{node.lineno} {name}")
    assert not offenders, f"exec/spawn call at {offenders}"


def test_subprocess_is_confined_to_the_proc_seam() -> None:
    offenders: list[str] = []
    for rel, tree in _modules():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(
                alias.name == "subprocess" for alias in node.names
            ):
                if rel != "core/proc.py":
                    offenders.append(f"{rel}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
                if rel != "core/proc.py":
                    offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, f"subprocess imported outside core/proc.py: {offenders}"


def test_no_cli_invocation_strings() -> None:
    """No module may hold a ``hermes ...`` command string: fleetwatch never shells out."""
    offenders: list[str] = []
    pattern = re.compile(r"^hermes(?:\s+[a-z]|$)")
    for rel, tree in _modules():
        if rel in CLI_STRING_ALLOWLIST:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value
                if pattern.search(text) or text in {"hermes_cli", "hermes_cli.main"}:
                    offenders.append(f"{rel}:{node.lineno} {text!r}")
    assert not offenders, f"hermes CLI string constant at {offenders}"


# --- runtime half (R-B1-2) -------------------------------------------------------


def test_run_argv_refuses_commands_outside_the_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hermes_fleetwatch.core import FleetwatchError, proc

    spawned: list[list[str]] = []

    def _explode(argv, **_kwargs):  # pragma: no cover - must never be reached
        spawned.append(list(argv))
        raise AssertionError("spawned a refused command")

    monkeypatch.setattr(proc.subprocess, "run", _explode)
    for argv in (
        ["rm", "-rf", "x"],
        ["sh", "-c", "kill 1"],
        [],
        ["git", "status"],
        ["git", "push"],
        ["git", "worktree", "prune"],
        ["/bin/ps", "-ax"],
        ["sysctl", "-w", "hw.memsize=1"],
        ["sysctl", "-n", "kern.maxproc"],
        ["sysctl", "hw.memsize"],
    ):
        with pytest.raises(FleetwatchError):
            proc.run_argv(argv)
    assert spawned == []


def test_run_argv_allows_the_read_only_plumbing(monkeypatch: pytest.MonkeyPatch) -> None:
    from hermes_fleetwatch.core import proc

    seen: list[list[str]] = []

    def _fake(argv, **kwargs):
        seen.append(list(argv))

        class _Done:
            returncode = 0
            stdout = "ok"

        return _Done()

    monkeypatch.setattr(proc.subprocess, "run", _fake)
    assert proc.run_argv(["ps", "-axeww"]) == (0, "ok")
    assert proc.run_argv(["sysctl", "-n", "hw.memsize"]) == (0, "ok")
    assert proc.run_argv(["git", "-C", "/repo", "rev-parse", "HEAD"]) == (0, "ok")
    assert proc.run_argv(["git", "worktree", "list", "--porcelain", "/repo"]) == (0, "ok")
    assert seen == [
        ["ps", "-axeww"],
        ["sysctl", "-n", "hw.memsize"],
        ["git", "-C", "/repo", "rev-parse", "HEAD"],
        ["git", "worktree", "list", "--porcelain", "/repo"],
    ]


def test_sysctl_literal_is_confined_to_the_proc_seam() -> None:
    """§7 invariant 1: the only argv allowlist that names ``sysctl`` is core/proc.py."""
    offenders: list[str] = []
    for rel, tree in _modules():
        if rel == "core/proc.py":
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and "sysctl" in node.value
            ):
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, f"sysctl literal outside core/proc.py at {offenders}"
