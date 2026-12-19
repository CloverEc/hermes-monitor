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
* ``federation/node.py`` — the opt-in M5b synthetic node may persist an explicit node
  identity via ``NodeIdentity.save()`` (never called implicitly; only for manual demos).
* ``federation/cursor.py`` — the explicit-path fwq2 cursor keyring writer used only by
  manual ``keyring`` CLI commands (atomic temp file replace/unlink and mode-0600 open);
  never called implicitly at startup.
* ``federation/provision.py`` — the explicit-path manual setup/join/revoke helpers
  (``hub-init``/``node-init``/``invite``/``join``): write only caller-supplied absolute
  paths with mode-0600 create-exclusive opens, never overwrite, never run implicitly.
* ``federation/store.py`` — the opt-in M5b Hub owns its explicit SQLite state store
  (in-memory or a caller-supplied state path); it is separate from the read-only core.
* ``core/logs.py`` — may mention logger-name prefixes such as ``hermes_cli``. Those
  are strings matched against log records, never argv to spawn.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "hermes_fleetwatch"
CORE = SRC / "core"

#: Files allowed to delete/rename their own scratch state.
DESTRUCTIVE_ALLOWLIST = {"core/sqlite_ro.py", "federation/cursor.py"}
#: Files allowed to create directories (scratch roots only + synthetic identity dir).
MKDIR_ALLOWLIST = {
    "core/sqlite_ro.py",
    "core/snapshot.py",
    "federation/node.py",
    "federation/provision.py",
}
#: Files allowed to write user-visible bytes.
WRITE_ALLOWLIST = {
    "__main__.py",
    "federation/node.py",
    "federation/cursor.py",
    "federation/provision.py",
}
#: Files allowed read-write SQLite handles (scratch copies + manual federation store).
SQLITE_RW_ALLOWLIST = {"core/sqlite_ro.py", "federation/store.py"}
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


def _modules(root: Path = SRC) -> list[tuple[str, ast.Module]]:
    out: list[tuple[str, ast.Module]] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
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


#: Names whose value the guard cannot see become this placeholder inside renders.
_PLACEHOLDER = "\x00"


def _render(node: ast.expr | None, env: dict[str, str | None]) -> str:
    """Render a string-valued expression to text, ``\x00`` for unknown pieces.

    Best-effort, one level deep: string constants, names bound in scope, ``+``
    concatenation, and f-strings whose parts are themselves renderable. An unbound
    ``FormattedValue`` renders as the placeholder, so ``f"file:{db}?mode=rw"`` still
    exposes the literal ``mode=rw`` suffix the guard cares about.
    """

    if node is None:
        return _PLACEHOLDER
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else _PLACEHOLDER
    if isinstance(node, ast.Name):
        value = env.get(node.id)
        return _PLACEHOLDER if value is None else value
    if isinstance(node, ast.JoinedStr):
        out: list[str] = []
        for part in node.values:
            if isinstance(part, ast.Constant):
                out.append(str(part.value))
            elif isinstance(part, ast.FormattedValue):
                out.append(_render(part.value, env))
            else:  # pragma: no cover - defensive
                out.append(_PLACEHOLDER)
        return "".join(out)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _render(node.left, env) + _render(node.right, env)
    return _PLACEHOLDER


def _poisoned_names(stmt: ast.stmt) -> set[str]:
    """Names assigned anywhere inside a compound statement: value now unknowable."""
    names: set[str] = set()
    for inner in ast.walk(stmt):
        if isinstance(inner, ast.Assign):
            names.update(t.id for t in inner.targets if isinstance(t, ast.Name))
        elif isinstance(inner, ast.AnnAssign) and isinstance(inner.target, ast.Name):
            names.add(inner.target.id)
    return names


def _scope_env(
    stmts: list[ast.stmt], inherited: Mapping[str, str | None] | None = None
) -> dict[str, str | None]:
    """Constant-propagate ``NAME = <renderable string>`` through one statement list.

    Statements run top to bottom, so the last assignment wins. ``inherited`` carries the
    enclosing constants in *for rendering only* — a local ``m = MODE`` therefore resolves
    to the module's value of ``MODE``, and so does a second copy of that copy. Locals still
    shadow: an assignment the guard cannot render poisons the name to ``None``. A compound
    block (``if``/``try``/``with``/``for``) may or may not run, so names it assigns are
    poisoned for the rest of the scope.

    Deliberate limits (best-effort): no inter-procedural *arguments*, no mutable containers
    or attributes, no loop fixpoint, nothing through ``.format``/``%``/``"".join``, no
    imports. Anything unproven renders as unknown rather than guessing, so the guard can
    only miss, never slander. What it *does* catch is pinned by
    ``test_value_flow_guard_follows_local_copies``.
    """

    env: dict[str, str | None] = dict(inherited or {})
    for stmt in stmts:
        if isinstance(stmt, ast.Assign):
            rendered = _render(stmt.value, env)
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    env[target.id] = None if _PLACEHOLDER in rendered else rendered
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            rendered = _render(stmt.value, env) if stmt.value is not None else _PLACEHOLDER
            env[stmt.target.id] = None if _PLACEHOLDER in rendered else rendered
        elif not isinstance(stmt, ast.Expr):
            for name in _poisoned_names(stmt):
                env[name] = None
    return env


def _param_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    args = fn.args
    names = {a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
    for extra in (args.vararg, args.kwarg):
        if extra is not None:
            names.add(extra.arg)
    return names


def _call_envs(tree: ast.Module) -> dict[int, dict[str, str | None]]:
    """Map ``id(call)`` to the constants visible at that call site.

    Module constants are visible inside functions; a function's own assignments
    shadow them; nested functions inherit their parent's then shadow again. One pass
    over the tree, so the sweep stays cheap on the whole package.
    """

    module_env = _scope_env(tree.body)
    envs: dict[int, dict[str, str | None]] = {}

    def walk(node: ast.AST, env: dict[str, str | None]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inner = _scope_env(child.body, env)
                for param in _param_names(child):
                    inner[param] = None  # a parameter shadows whatever the enclosing scope had
                walk(child, inner)
            else:
                if isinstance(child, ast.Call):
                    envs[id(child)] = env
                walk(child, env)

    walk(tree, module_env)
    return envs


def _mode_arg(node: ast.Call, index: int) -> ast.expr | None:
    mode: ast.expr | None = node.args[index] if len(node.args) > index else None
    for keyword in node.keywords:
        if keyword.arg == "mode":
            mode = keyword.value
    return mode


def _scan_write_opens(root: Path) -> list[str]:
    """Offenders for builtin ``open`` / ``Path.open`` requesting a write mode."""
    offenders: list[str] = []
    for rel, tree in _modules(root):
        if rel in WRITE_ALLOWLIST:
            continue
        envs = _call_envs(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node) or ""
            if name == "open":
                mode_node = _mode_arg(node, 1)
            elif name.endswith(".open"):
                mode_node = _mode_arg(node, 0)
            else:
                continue
            rendered = _render(mode_node, envs.get(id(node), {}))
            # Placeholder is not a mode character, so unknown modes cannot accuse.
            if WRITE_MODE_CHARS & set(rendered.replace(_PLACEHOLDER, "")):
                offenders.append(f"{rel}:{node.lineno} {name}(mode={rendered!r})")
    return offenders


def _scan_sqlite_modes(root: Path) -> list[str]:
    """Offenders for sqlite connections whose URI does not pin ``mode=ro``.

    ``core/sqlite_ro.py`` is allowed read-write handles for disposable scratch copies, and
    ``federation/store.py`` is the separate manual Hub state store. Every other module
    must go through the scratch seam (or pin ``mode=ro`` explicitly). ``:memory:`` is
    exempt.

    Fails closed: an argument the guard cannot resolve counts as an offender, because
    the sqlite3 default is a read-write open. A false positive is a one-line
    allowlist entry; a false negative is a silent write handle.
    """
    offenders: list[str] = []
    for rel, tree in _modules(root):
        if rel in SQLITE_RW_ALLOWLIST:
            continue
        envs = _call_envs(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if (_call_name(node) or "") not in {"sqlite3.connect", "connect"}:
                continue
            uri_node = node.args[0] if node.args else None
            rendered = _render(uri_node, envs.get(id(node), {}))
            if rendered.startswith(":memory:"):
                continue
            match = re.search(r"[?&]mode=([A-Za-z]+)", rendered)
            if match is None or match.group(1) != "ro":
                offenders.append(f"{rel}:{node.lineno} connect(uri={rendered!r})")
    return offenders


def test_no_open_for_writing_outside_main() -> None:
    """``open``/``Path.open`` must not request a write mode outside the allowlist.

    The mode argument is resolved through module- and function-scope constants, ``+``
    and one-level f-strings (m2d-05), so ``MODE = "w"; open(p, MODE)`` is caught just
    like the literal — including a local ``m = MODE`` copy. See ``_scope_env`` for the
    deliberate limits.
    """
    offenders = _scan_write_opens(SRC)
    assert not offenders, f"write-mode open outside allowlist: {offenders}"


def test_sqlite_connections_pin_read_only_mode() -> None:
    """Every sqlite handle outside the scratch-copy seam must be ``mode=ro`` (m2d-05)."""
    offenders = _scan_sqlite_modes(SRC)
    assert not offenders, f"sqlite connection without mode=ro: {offenders}"


def test_value_flow_guard_catches_planted_constant_and_fstring_modes(tmp_path: Path) -> None:
    """The guard must die on the shapes a literal-only scan cannot see (m2d-05).

    Reviewer case: ``MODE = "mode=rw"`` at module scope, then a call that assembles
    the URI with an f-string. Neither token appears as a literal argument.
    """
    pkg = tmp_path / "planted"
    pkg.mkdir()
    (pkg / "bad.py").write_text(
        'MODE = "w"\n'
        'FLAGS = "a"\n'
        'URI_SUFFIX = "mode=rw"\n'
        "def sink(path, db):\n"
        "    handle = open(path, MODE)\n"
        "    return open(f'{path}.log', FLAGS + MODE), handle\n"
        "def conn(db):\n"
        "    return sqlite3.connect(f'file:{db}?{URI_SUFFIX}', uri=True)\n",
        encoding="utf-8",
    )
    offenders = _scan_write_opens(pkg)
    assert len(offenders) == 2, offenders
    assert all("open(mode=" in item for item in offenders), offenders
    sqlite_offenders = _scan_sqlite_modes(pkg)
    assert len(sqlite_offenders) == 1, sqlite_offenders
    assert "mode=rw" in sqlite_offenders[0]


def test_value_flow_guard_follows_local_copies(tmp_path: Path) -> None:
    """A local copy of a module constant is still that constant (m3f-M5).

    The docstring used to claim this was out of reach. It was: ``_scope_env`` started from
    an empty mapping, so ``m = MODE`` rendered as unknown and the guard went quiet. Now the
    enclosing scope seeds rendering, so one copy and two copies both resolve.
    """
    pkg = tmp_path / "copied"
    pkg.mkdir()
    (pkg / "copy.py").write_text(
        'MODE = "w"\n'
        "def sink(path, mode_input):\n"
        "    m = MODE\n"
        "    n = m\n"
        "    open(path, n)\n"
        "    return open(path, mode_input)\n",
        encoding="utf-8",
    )
    offenders = _scan_write_opens(pkg)
    # one copy (line 5) is caught; the parameter is unknown and is not guessed at (line 6)
    assert offenders == ["copy.py:5 open(mode='w')"], offenders


def test_value_flow_guard_accepts_read_only_shapes(tmp_path: Path) -> None:
    pkg = tmp_path / "clean"
    pkg.mkdir()
    (pkg / "good.py").write_text(
        'MODE = "r"\n'
        "def sink(path, db):\n"
        "    open(path, MODE)\n"
        "    return sqlite3.connect(f'file:{db}?mode=ro', uri=True)\n",
        encoding="utf-8",
    )
    assert _scan_write_opens(pkg) == []
    assert _scan_sqlite_modes(pkg) == []


def test_value_flow_guard_stops_at_unknowns(tmp_path: Path) -> None:
    """An unknown file mode is not guessed; an unknown sqlite URI fails closed.

    ``open`` defaults to read, so an unresolvable mode is not evidence of a write.
    ``sqlite3.connect`` defaults to read-write, so an unresolvable URI IS reported —
    the guard may be annoying, never permissive.
    """
    pkg = tmp_path / "unknown"
    pkg.mkdir()
    (pkg / "fuzzy.py").write_text(
        "import os\n"
        "def sink(path, mode, flag):\n"
        "    if flag:\n"
        "        mode = 'w'\n"
        "    open(path, mode)\n"
        "    return sqlite3.connect(os.environ['DB_URI'], uri=True)\n",
        encoding="utf-8",
    )
    assert _scan_write_opens(pkg) == []
    offenders = _scan_sqlite_modes(pkg)
    assert len(offenders) == 1 and "fuzzy.py:6" in offenders[0], offenders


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
