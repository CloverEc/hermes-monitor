"""``hermes-fleetwatch`` console entry point (DESIGN §6.3).

M1b surface: ``snapshot`` reads every configured local ``HERMES_HOME`` (or a single
``--home`` override) and prints the assembled JSON snapshot. Exit codes: ``0`` all
signals read, ``3`` at least one signal was unreachable, ``4`` fatal configuration
error. Boards are surfaced only when the config's ``boards.include`` names them, or
when ``--board`` adds a pattern for this run. ``--json`` emits compact JSON; without
it the same document is pretty-printed. ``--out`` writes to an explicit path instead
of stdout — the only file this CLI ever writes.

M3a adds ``sessions list|messages|search|relations``: a read-only, allowlist-scoped
view of one profile's transcript history. The handlers are thin wrappers around
``core.sessions`` (the same facade the M4 MCP tools will call), so there is exactly one
implementation of cursors, budgets and redaction. Exit codes match the snapshot
command: ``0`` for an ``ok``/``empty`` envelope, ``3`` for any other state, ``4`` for a
configuration error.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

from hermes_fleetwatch.core.config import BoardScope, Config, ConfigError, load_json_file
from hermes_fleetwatch.core.rules import suppress_duplicate_liveness
from hermes_fleetwatch.core.sessions import SessionsApi
from hermes_fleetwatch.core.snapshot import (
    LocalFleetSnapshot,
    NodeSnapshot,
    Snapshot,
    collect_local,
    exit_status,
)

__all__ = ["EXIT_CONFIG", "EXIT_OK", "EXIT_PARTIAL", "build_parser", "main"]

EXIT_OK: Final = 0
EXIT_PARTIAL: Final = 3
EXIT_CONFIG: Final = 4


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hermes-fleetwatch",
        description="Read-only, token-free monitoring for Hermes Agent.",
    )
    sub = parser.add_subparsers(dest="command", metavar="{snapshot,findings,sessions,federation}")
    snap = sub.add_parser("snapshot", help="read one local HERMES_HOME and print JSON")
    _add_source_args(snap)
    snap.add_argument("--out", metavar="FILE", help="write the snapshot to FILE")
    force = snap.add_argument(
        "--force",
        action="store_true",
        help="allow --out inside a configured HERMES_HOME (read-only invariant override)",
    )
    force.default = False
    snap.add_argument(
        "--all",
        action="store_true",
        dest="all_findings",
        help="include healthy (ok) verdicts in the findings section",
    )
    snap.add_argument(
        "--no-suppressed",
        action="store_true",
        dest="no_suppressed",
        help="drop the ticker_silent row when scheduler_alive already fires (m2d-03)",
    )
    snap.add_argument("--json", action="store_true", dest="json_output", help="compact JSON")

    findings = sub.add_parser(
        "findings", help="print M2a rule verdicts (firing + insufficient by default)"
    )
    _add_source_args(findings)
    findings.add_argument(
        "--all",
        action="store_true",
        dest="all_findings",
        help="include healthy (ok) verdicts as well",
    )
    findings.add_argument(
        "--no-suppressed",
        action="store_true",
        dest="no_suppressed",
        help="drop the ticker_silent row when scheduler_alive already fires (m2d-03)",
    )
    findings.add_argument("--json", action="store_true", dest="json_output", help="compact JSON")

    _add_sessions_parser(sub)
    try:
        from hermes_fleetwatch.federation.cli import add_parser as _add_federation_parser
    except Exception:
        # Fail open (contract test 9): federation is optional and manual-start.  The
        # vendored plugin copy omits it (ImportError), and a broken optional install
        # must not break core snapshot/findings/sessions commands or raise into callers.
        pass
    else:
        _add_federation_parser(sub)
    return parser


def _add_sessions_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """``sessions`` group: read-only history over exactly one HERMES_HOME (DESIGN §5.9)."""
    sessions = sub.add_parser(
        "sessions",
        help="read-only session history for one allow-listed profile",
        description="Read-only session history (DESIGN §5.9); every response is an envelope.",
    )
    group = sessions.add_subparsers(
        dest="sessions_command", metavar="{list,messages,search,relations}"
    )

    def leaf(name: str, help_text: str) -> argparse.ArgumentParser:
        child = group.add_parser(name, help=help_text)
        _add_home_args(child)
        child.add_argument(
            "--profile",
            required=True,
            metavar="NAME",
            help="Hermes profile name; must appear in sessions.allow_profiles",
        )
        child.add_argument("--json", action="store_true", dest="json_output", help="compact JSON")
        return child

    listing = leaf("list", "list sessions, newest activity first")
    _add_page_args(listing)
    listing.add_argument("--include-archived", action="store_true", dest="include_archived")

    messages = leaf("messages", "bounded message page for one session")
    messages.add_argument("--session", required=True, metavar="SESSION_ID")
    _add_page_args(messages)
    _add_filter_args(messages)
    messages.add_argument("--include-inactive", action="store_true", dest="include_inactive")

    search = leaf("search", "FTS5 keyword search across (or inside) one profile")
    search.add_argument("--query", required=True, metavar="TEXT")
    search.add_argument("--session", metavar="SESSION_ID", help="scope the search to one session")
    _add_page_args(search)
    _add_filter_args(search)
    search.add_argument("--include-inactive", action="store_true", dest="include_inactive")

    relations = leaf("relations", "recorded-only parent/children/delegations/workers")
    relations.add_argument("--session", required=True, metavar="SESSION_ID")


def _add_home_args(parser: argparse.ArgumentParser) -> None:
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--config", metavar="PATH", help="JSON config file (DESIGN §6.4)")
    source.add_argument(
        "--homes",
        metavar="HERMES_HOME",
        action="append",
        help="HERMES_HOME to read (exactly one for sessions)",
    )
    source.add_argument("--home", metavar="HERMES_HOME", help="single HERMES_HOME override")


def _add_page_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=int, metavar="N", help="page size (default 30, max 100)")
    parser.add_argument("--cursor", metavar="CURSOR", help="opaque next_cursor from a prior page")
    parser.add_argument("--order", choices=("asc", "desc"), help="page order")
    parser.add_argument("--since", metavar="WHEN", help="ISO-8601 timestamp or e.g. 24h")
    parser.add_argument("--until", metavar="WHEN", help="ISO-8601 timestamp or e.g. 24h")


def _add_filter_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--role", metavar="ROLE", help="filter by message role")
    parser.add_argument(
        "--tools",
        metavar="calls|results|errors",
        help="comma-separated tool detail selectors (default: bodies withheld)",
    )
    parser.add_argument("--max-chars", type=int, metavar="N", help="per-message character cap")


def _add_source_args(parser: argparse.ArgumentParser) -> None:
    """``--config`` / ``--homes`` / ``--home`` + board scope, shared by every command."""
    source = parser.add_mutually_exclusive_group()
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
    parser.add_argument(
        "--board",
        metavar="SLUG",
        action="append",
        dest="boards",
        help="add a board slug pattern (fnmatch) to the include scope for this run",
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "sessions":
        return _run_sessions(args)
    if args.command == "federation":
        from hermes_fleetwatch.federation.cli import run as _run_federation

        return _run_federation(args)

    if args.command not in {"snapshot", "findings"}:
        print(
            "error: a subcommand is required; try "
            "'hermes-fleetwatch snapshot --homes <HERMES_HOME>', "
            "'hermes-fleetwatch findings --homes <HERMES_HOME>', "
            "'hermes-fleetwatch sessions list --home <HERMES_HOME> --profile <NAME>' or "
            "'hermes-fleetwatch federation status --config <FILE>'",
            file=sys.stderr,
        )
        return EXIT_CONFIG

    try:
        cfg = _config_from_args(args)
        if args.command == "snapshot":
            _check_out_path(args, cfg)
        snapshot = collect_local(cfg)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    if args.command == "findings":
        return _print_findings(snapshot, args)

    text = snapshot.to_json(
        indent=None if args.json_output else 2,
        all_findings=bool(getattr(args, "all_findings", False)),
        no_suppressed=bool(getattr(args, "no_suppressed", False)),
    )
    if args.out:
        try:
            Path(args.out).expanduser().write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"error: cannot write snapshot to {args.out}: {exc}", file=sys.stderr)
            return EXIT_CONFIG
    else:
        print(text)
    return exit_status(snapshot)


def _run_sessions(args: argparse.Namespace) -> int:
    """Dispatch one ``sessions`` subcommand and print its envelope (read-only)."""
    if getattr(args, "sessions_command", None) not in {"list", "messages", "search", "relations"}:
        print(
            "error: sessions needs one of list|messages|search|relations",
            file=sys.stderr,
        )
        return EXIT_CONFIG
    try:
        cfg = _config_from_args(args)
        if len(cfg.homes) != 1:
            raise ConfigError(
                "sessions reads exactly one HERMES_HOME; pass --home or a config with one home"
            )
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG

    api = SessionsApi(home=cfg.homes[0], cfg=cfg.sessions, redaction=cfg.redaction)
    command = args.sessions_command
    # ``relations`` takes no page/window flags, so read them defensively rather than
    # defining unused options on that leaf.
    window = {"since": getattr(args, "since", None), "until": getattr(args, "until", None)}
    page = {
        "limit": getattr(args, "limit", None),
        "cursor": getattr(args, "cursor", None),
        "order": getattr(args, "order", None),
    }
    if command == "list":
        result = api.list(
            args.profile,
            include_archived=getattr(args, "include_archived", False),
            **{k: v for k, v in {**page, **window}.items() if v is not None},
        )
    elif command == "messages":
        result = api.messages(
            args.profile,
            args.session,
            include_inactive=getattr(args, "include_inactive", False),
            role=getattr(args, "role", None),
            tools=getattr(args, "tools", None),
            max_chars=getattr(args, "max_chars", None),
            **{k: v for k, v in {**page, **window}.items() if v is not None},
        )
    elif command == "search":
        result = api.search(
            args.profile,
            args.query,
            session=getattr(args, "session", None),
            include_inactive=getattr(args, "include_inactive", False),
            role=getattr(args, "role", None),
            tools=getattr(args, "tools", None),
            max_chars=getattr(args, "max_chars", None),
            **{k: v for k, v in {**page, **window}.items() if v is not None},
        )
    else:
        result = api.relations(args.profile, args.session)

    print(
        json.dumps(
            result, sort_keys=True, indent=None if getattr(args, "json_output", False) else 2
        )
    )
    return EXIT_OK if result.get("state") in {"ok", "empty"} else EXIT_PARTIAL


def _print_findings(snapshot: Snapshot, args: argparse.Namespace) -> int:
    """Render findings; exit 3 when at least one verdict is firing (DESIGN §6.3)."""
    findings = [item for node in _node_list(snapshot) for item in node.findings]
    if not args.all_findings:
        findings = [item for item in findings if item.get("state") != "ok"]
    suppressed: list[dict[str, Any]] = []
    if getattr(args, "no_suppressed", False):
        findings, suppressed = suppress_duplicate_liveness(findings)
    doc = {
        "schema_version": 1,
        "read_at": snapshot.read_at,
        "findings": findings,
    }
    if getattr(args, "no_suppressed", False):
        doc["findings_suppressed"] = [
            {"finding_id": item.get("finding_id"), "rule": item.get("rule")} for item in suppressed
        ]
    print(json.dumps(doc, sort_keys=True, indent=None if args.json_output else 2))
    return EXIT_PARTIAL if any(item.get("state") == "firing" for item in findings) else EXIT_OK


def _node_list(snapshot: Snapshot) -> list[NodeSnapshot]:
    return list(snapshot.nodes) if isinstance(snapshot, LocalFleetSnapshot) else [snapshot]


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

    # ``sessions`` leaves do not define ``--boards``: board scope is a snapshot/findings
    # concern and must not leak into a history read.
    if getattr(args, "boards", None):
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
