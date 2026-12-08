"""``hermes-fleetwatch`` console entry point (DESIGN §6.3).

M1b surface: ``snapshot`` reads every configured local ``HERMES_HOME`` (or a single
``--home`` override) and prints the assembled JSON snapshot. Exit codes: ``0`` all
signals read, ``3`` at least one signal was unreachable, ``4`` fatal configuration
error. Boards are surfaced only when the config's ``boards.include`` names them, or
when ``--board`` adds a pattern for this run. ``--json`` emits compact JSON; without
it the same document is pretty-printed. ``--out`` writes to an explicit path instead
of stdout — the only file this CLI ever writes.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path
from typing import Final

from hermes_fleetwatch.core.config import BoardScope, Config, ConfigError, load_json_file
from hermes_fleetwatch.core.snapshot import collect_local, exit_status

__all__ = ["EXIT_CONFIG", "EXIT_OK", "EXIT_PARTIAL", "build_parser", "main"]

EXIT_OK: Final = 0
EXIT_PARTIAL: Final = 3
EXIT_CONFIG: Final = 4


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hermes-fleetwatch",
        description="Read-only, token-free monitoring for Hermes Agent.",
    )
    sub = parser.add_subparsers(dest="command", metavar="snapshot")
    snap = sub.add_parser("snapshot", help="read one local HERMES_HOME and print JSON")
    source = snap.add_mutually_exclusive_group()
    source.add_argument("--config", metavar="PATH", help="JSON config file (DESIGN §6.4)")
    source.add_argument(
        "--homes",
        metavar="HERMES_HOME",
        action="append",
        help="HERMES_HOME to read (required; may be repeated)",
    )
    source.add_argument(
        "--home",
        metavar="HERMES_HOME",
        help="single HERMES_HOME override for a quick one-home run",
    )
    snap.add_argument(
        "--board",
        metavar="SLUG",
        action="append",
        dest="boards",
        help="add a board slug pattern (fnmatch) to the include scope for this run",
    )
    snap.add_argument("--out", metavar="FILE", help="write the snapshot to FILE")
    force = snap.add_argument(
        "--force",
        action="store_true",
        help="allow --out inside a configured HERMES_HOME (read-only invariant override)",
    )
    force.default = False
    snap.add_argument("--json", action="store_true", dest="json_output", help="compact JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command != "snapshot":
        print(
            "error: a subcommand is required; try "
            "'hermes-fleetwatch snapshot --homes <HERMES_HOME>'",
            file=sys.stderr,
        )
        return EXIT_CONFIG

    try:
        cfg = _config_from_args(args)
        _check_out_path(args, cfg)
        snapshot = collect_local(cfg)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    text = snapshot.to_json(indent=None if args.json_output else 2)
    if args.out:
        try:
            Path(args.out).expanduser().write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot write snapshot to {args.out}: {exc}", file=sys.stderr)
            return EXIT_CONFIG
    else:
        print(text)
    return exit_status(snapshot)


def _config_from_args(args: argparse.Namespace) -> Config:
    selected = [value for value in (args.config, args.homes, args.home) if value]
    if len(selected) > 1:
        raise ConfigError("--config, --homes and --home are mutually exclusive")
    if args.home:
        cfg = Config.from_mapping({"homes": [args.home]})
    elif args.config:
        cfg = load_json_file(args.config)
    elif args.homes:
        cfg = Config.from_mapping({"homes": list(args.homes)})
    else:
        raise ConfigError(
            "--config, --homes or --home is required; refusing to assume an implicit HERMES_HOME"
        )

    if args.boards:
        cfg = replace(
            cfg,
            boards=BoardScope(
                include=cfg.boards.include + tuple(args.boards),
                exclude=cfg.boards.exclude,
            ),
        )

    missing = [str(home) for home in cfg.homes if not home.is_dir()]
    if missing:
        raise ConfigError(f"HERMES_HOME does not exist or is not a directory: {', '.join(missing)}")
    return cfg


def _check_out_path(args: argparse.Namespace, cfg: Config) -> None:
    """Refuse to write the snapshot inside a Hermes home (RV-M1 R-B1-3).

    Reading is read-only by construction; writing the output *into* a home would break
    that, so it needs an explicit ``--force``.
    """
    if not args.out or getattr(args, "force", False):
        return
    target = Path(args.out).expanduser().resolve()
    for home in cfg.homes:
        try:
            target.relative_to(home.expanduser().resolve())
        except ValueError:
            continue
        raise ConfigError(
            f"refusing to write --out inside a configured HERMES_HOME ({home}); "
            "choose a path outside it or pass --force"
        )


if __name__ == "__main__":
    sys.exit(main())
