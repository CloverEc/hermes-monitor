"""Service-unit TEMPLATES rendered to text only (M5c slice 5).

Nothing here writes a file, installs a unit, calls launchctl/systemctl, or starts a
service.  Callers render a launchd plist or a systemd user unit and decide themselves
what (if anything) to do with the text.  Arguments are validated so rendered units
cannot contain injected lines or control characters.
"""

from __future__ import annotations

import plistlib
import re
from collections.abc import Sequence

from .config import ConfigError

__all__ = [
    "render_launchd_plist",
    "render_systemd_user_unit",
    "service_command",
]

_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_arg(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError("service template arguments must be non-empty strings")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ConfigError("service template arguments must not contain control characters")
    return value


def _validate_path(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    _validate_arg(value)
    if not value.startswith("/"):
        raise ConfigError(f"{label} must be an absolute path")
    if ".." in value.split("/"):
        raise ConfigError(f"{label} must not contain '..'")
    return value


def _quote_systemd(arg: str) -> str:
    if arg and all(ch.isalnum() or ch in "/._-:@+=," for ch in arg):
        return arg.replace("%", "%%")
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def service_command(config_path: str, *, executable: str = "hermes-fleetwatch") -> list[str]:
    """The explicit foreground serve command a rendered unit would run."""
    _validate_arg(executable)
    explicit_config = _validate_path(config_path, "config path")
    assert explicit_config is not None
    return [executable, "federation", "serve", "--config", explicit_config]


def render_launchd_plist(
    program: Sequence[str],
    *,
    label: str = "com.fleetwatch.federation.hub",
    stdout_path: str | None = None,
    stderr_path: str | None = None,
    working_directory: str | None = None,
) -> str:
    """Return a launchd plist XML string.  Never writes or installs anything."""
    if not isinstance(label, str) or not _LABEL_RE.match(label):
        raise ConfigError("launchd label is invalid")
    args = [_validate_arg(item) for item in program]
    if not args:
        raise ConfigError("launchd program arguments must not be empty")
    payload: dict[str, object] = {
        "Label": label,
        "ProgramArguments": args,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
    }
    out_path = _validate_path(stdout_path, "stdout_path")
    err_path = _validate_path(stderr_path, "stderr_path")
    work_dir = _validate_path(working_directory, "working_directory")
    if out_path is not None:
        payload["StandardOutPath"] = out_path
    if err_path is not None:
        payload["StandardErrorPath"] = err_path
    if work_dir is not None:
        payload["WorkingDirectory"] = work_dir
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")


def render_systemd_user_unit(
    program: Sequence[str],
    *,
    description: str = "FleetWatch federation Hub (manual-start template)",
    working_directory: str | None = None,
) -> str:
    """Return a systemd *user* unit text.  Never writes or installs anything."""
    if not isinstance(description, str) or not description.strip():
        raise ConfigError("systemd description must be non-empty")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in description):
        raise ConfigError("systemd description must not contain control characters")
    args = [_validate_arg(item) for item in program]
    if not args:
        raise ConfigError("systemd program arguments must not be empty")
    work_dir = _validate_path(working_directory, "working_directory")
    exec_start = " ".join(_quote_systemd(item) for item in args)
    lines = [
        "[Unit]",
        f"Description={description}",
        "",
        "[Service]",
        "Type=simple",
    ]
    if work_dir is not None:
        lines.append(f"WorkingDirectory={work_dir}")
    lines.extend(
        [
            f"ExecStart={exec_start}",
            "Restart=on-failure",
            "RestartSec=5",
            "NoNewPrivileges=true",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )
    return "\n".join(lines)
