"""Resource health — CPU, memory, disk-free and subtree sizes (DESIGN §5.6, M2b [OW]).

Owner mandate 2026-12-09: **CPU, memory and disk-free space must be surfaced.** This
module is a set of pure, stdlib-only collectors; it never mutates anything and never
imports ``psutil`` (DESIGN §3 import guard, [RV minor-3]).

Collection plan, one envelope per metric group:

* ``resources.cpu`` — ``os.getloadavg()`` plus per-pid ``ps -o pid=,rss=,pcpu=`` for the
  live gateway pids that :mod:`hermes_fleetwatch.core.gateway` already resolved. The
  scan goes through the single :data:`~hermes_fleetwatch.core.proc.RunFn` seam; this
  module starts no subprocess of its own.
* ``resources.memory`` — gateway pid-tree RSS summed from the same ``ps`` read; host
  totals from ``/proc/meminfo`` on Linux and the read-only ``hw.memsize`` probe on
  macOS. That probe is optional: absent ⇒ the *host-total channel* degrades to
  ``unknown``, the envelope still reports RSS, never fails (DESIGN §7 invariant 1).
* ``resources.disk`` — ``os.statvfs()`` for the home's volume (bytes + percent). A
  disk below the configured minimum flips ``value.below_minimum`` but stays ``ok``:
  §5.6 names no detector id, so resource *findings* are M3/per-DESIGN.
* ``resources.usage`` — an ``os.walk`` du of the home's top-level buckets
  (``profiles/``, ``logs/``, ``cache/``), ``state.db`` + WAL sidecar sizes, per-profile
  log sizes, and ``skills/.usage.json`` metadata.

``os.walk`` uses ``followlinks=False`` (symlink loops cannot recurse), never opens the
entries it stats (FIFOs/sockets are skipped by mode, not read), and caps at
``du_max_entries``; hitting the cap or an unreadable directory yields ``ok`` with
``value.partial=True`` and a reason — a bounded walk is not a failed poll.

The du cache is **in-memory, process-lifetime only** (``du_cache_ttl_s``): it is never
written to disk, so fleetwatch leaves no cache artifacts behind.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from . import envelope
from .config import Config
from .proc import RunFn, read_hw_memsize, run_argv
from .profile_scope import DEFAULT_PROFILE, ProfileGate

__all__ = ["BUCKET_NAMES", "collect_resources"]

#: Top-level ``~/.hermes`` buckets reported individually by the du walk (§5.6).
BUCKET_NAMES: tuple[str, ...] = ("profiles", "logs", "cache")

#: Parse at most this many bytes of ``skills/.usage.json`` for the activity summary.
_USAGE_JSON_MAX_BYTES = 1_048_576

#: Process-lifetime du cache: ``(home, max_entries, denied) -> (sampled_at, result)``.
_DU_CACHE: dict[tuple[str, int, tuple[str, ...]], tuple[float, dict[str, Any]]] = {}
_DU_CACHE_LOCK = threading.Lock()

#: ``ps`` stat one-liner: pid, resident set size (KiB) and lifetime %CPU, no header.
_PS_STATS_ARGV = ("ps", "-o", "pid=,rss=,pcpu=", "-p")


def collect_resources(
    home: Path,
    cfg: Config,
    *,
    gateway: dict[str, Any] | None = None,
    run: RunFn = run_argv,
    now: float | None = None,
    platform: str | None = None,
    statvfs: Callable[[str], Any] | None = None,
    meminfo_path: str | Path | None = None,
    gate: ProfileGate | None = None,
) -> dict[str, Any]:
    """Return the four §5.6 metric envelopes for ``home``.

    Args:
        home: One configured Hermes home.
        cfg: Validated config; ``cfg.resources`` supplies budgets and thresholds.
        gateway: The ``gateway`` section already collected for this home. Its
            ``gateway.topology.value.live_pids`` is the only pid source — resources
            never re-derive gateway processes.
        run: Injectable subprocess seam (``ps`` and the macOS host-total probe).
        now: Epoch seconds for ``read_at``/cache age (tests pin it).
        platform: Override ``sys.platform`` (hermetic tests force Linux/macOS).
        statvfs: Override ``os.statvfs`` (hermetic tests return a synthetic result).
        meminfo_path: Override ``/proc/meminfo`` on the Linux host-total path.
    """
    read_at = int(time.time() if now is None else now)
    sampled_at = time.time() if now is None else float(now)
    plat = sys.platform if platform is None else platform
    statvfs_fn = os.statvfs if statvfs is None else statvfs

    pids = _gateway_live_pids(gateway)
    stats, proc_error = _ps_stats(pids, run)
    gate = ProfileGate.from_config(cfg) if gate is None else gate

    return {
        "resources.cpu": _collect_cpu(stats, proc_error, pids, read_at),
        "resources.memory": _collect_memory(
            stats, proc_error, pids, run, plat, meminfo_path, read_at
        ),
        "resources.disk": _collect_disk(home, cfg, statvfs_fn, read_at),
        "resources.usage": _collect_usage(home, cfg, sampled_at, read_at, gate=gate),
    }


def _profile_usage_skip(home: Path, gate: ProfileGate) -> frozenset[str]:
    """Profile directories the usage walk must not measure.

    Every top-level directory under ``profiles/`` the gate does not allow — a denied
    profile *or* a ``.deleted`` tombstone.  The gate's discovery deliberately omits
    tombstones from its *denied* evidence, so they have to be added back here: otherwise
    the du walk would still bill a retired profile's bytes.  Excluded here, a hidden
    subtree's bytes are absent from the buckets and totals exactly as if it never existed.
    """
    profiles = Path(home) / "profiles"
    try:
        # Materialize the listing inside the try: on Python <3.13 Path.iterdir()
        # is a generator, so a missing profiles/ directory would otherwise raise
        # FileNotFoundError lazily at consumption time, outside this guard.
        entries = list(profiles.iterdir())
    except OSError:
        return frozenset()
    return frozenset(
        entry.name for entry in entries if entry.is_dir() and not gate.allows(entry.name)
    )


# --- CPU ---------------------------------------------------------------------------


def _collect_cpu(
    stats: Sequence[dict[str, Any]],
    proc_error: str | None,
    pids: Sequence[int],
    read_at: int,
) -> dict[str, Any]:
    try:
        load = os.getloadavg()
    except (AttributeError, OSError):
        return envelope(
            "resources.cpu",
            value={
                "loadavg": None,
                "gateway_pids": list(pids),
                "per_pid": [],
                "cpu_percent_total": None,
                "proc_error": proc_error,
            },
            state="unknown",
            source="os.getloadavg + " + " ".join(_PS_STATS_ARGV),
            reason="host load average is unavailable on this platform",
            code="E_PLATFORM_UNSUPPORTED",
            read_at=read_at,
        )

    per_pid = [
        {
            "pid": row["pid"],
            "rss_bytes": row["rss_kb"] * 1024,
            "cpu_percent": row["cpu_percent"],
        }
        for row in stats
    ]
    value: dict[str, Any] = {
        "loadavg": {"1m": load[0], "5m": load[1], "15m": load[2]},
        "gateway_pids": list(pids),
        "gateway_pid_count": len(pids),
        "per_pid": per_pid,
        # Never publish 0.0 for "not measured": a numeric empty-as-health value is
        # exactly what DESIGN §3.2 forbids.
        "cpu_percent_total": (
            None if proc_error is not None else round(sum(row["cpu_percent"] for row in stats), 2)
        ),
        "partial": proc_error is not None,
    }
    reason = f"load {load[0]:.2f}/{load[1]:.2f}/{load[2]:.2f}; {len(pids)} live gateway pid(s)"
    if proc_error is not None:
        value["proc_error"] = proc_error
        reason += f"; per-pid cpu unreadable ({proc_error})"
        if pids and not per_pid:
            # Gateway pids are known but their counters are not: report unknown, never
            # ok — and count it against host health. FM-31f (review): this branch is a
            # *failed readable channel*, not a missing OS probe channel, so it must not
            # carry E_PLATFORM_UNSUPPORTED (which host aggregates skip as not-applicable).
            return envelope(
                "resources.cpu",
                value=value,
                state="unknown",
                source="os.getloadavg + " + " ".join(_PS_STATS_ARGV),
                reason=reason + "; per-pid cpu is unknown, not zero",
                code="E_PARTIAL_NODE",
                read_at=read_at,
            )
    return envelope(
        "resources.cpu",
        value=value,
        state="ok",
        source="os.getloadavg + " + " ".join(_PS_STATS_ARGV),
        reason=reason,
        read_at=read_at,
    )


# --- memory ------------------------------------------------------------------------


def _collect_memory(
    stats: Sequence[dict[str, Any]],
    proc_error: str | None,
    pids: Sequence[int],
    run: RunFn,
    platform: str,
    meminfo_path: str | Path | None,
    read_at: int,
) -> dict[str, Any]:
    host = _host_memory(platform, run, meminfo_path)
    rss_known = proc_error is None
    gateway_rss = sum(row["rss_kb"] * 1024 for row in stats) if rss_known else None
    per_pid = [{"pid": row["pid"], "rss_bytes": row["rss_kb"] * 1024} for row in stats]
    value: dict[str, Any] = {
        "host_total_bytes": host.get("total_bytes"),
        "host_available_bytes": host.get("available_bytes"),
        "host_source": host.get("source"),
        "host_state": host["state"],
        "host_reason": host.get("reason"),
        "gateway_rss_bytes": gateway_rss,
        "gateway_pid_count": len(pids),
        "per_pid": per_pid,
        "partial": proc_error is not None or host["state"] != "ok",
    }

    if not rss_known and host["state"] != "ok":
        return envelope(
            "resources.memory",
            value=value,
            state="unknown",
            source="ps + host memory probe",
            reason=(
                f"neither gateway RSS ({proc_error}) nor host memory total "
                f"({host.get('reason')}) could be read"
            ),
            code="E_PARSE",
            read_at=read_at,
        )

    pieces: list[str] = []
    if host["state"] == "ok":
        pieces.append(f"host total {host['total_bytes']} bytes")
        if host.get("available_bytes") is not None:
            pieces.append(f"available {host['available_bytes']} bytes")
    else:
        pieces.append(f"host total unavailable ({host.get('reason')})")
    if rss_known:
        pieces.append(f"gateway RSS {gateway_rss} bytes across {len(pids)} pid(s)")
    else:
        pieces.append(f"gateway RSS unavailable ({proc_error})")
    value["reason"] = "; ".join(pieces)
    return envelope(
        "resources.memory",
        value=value,
        state="ok",
        source="ps + host memory probe",
        reason="; ".join(pieces),
        read_at=read_at,
    )


def _host_memory(platform: str, run: RunFn, meminfo_path: str | Path | None) -> dict[str, Any]:
    """Host RAM totals: ``/proc/meminfo`` (Linux) or the optional macOS probe."""
    if platform.startswith("linux"):
        path = Path("/proc/meminfo") if meminfo_path is None else Path(meminfo_path)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            return {
                "state": "unknown",
                "reason": f"cannot read {path}: {exc}",
                "source": str(path),
            }
        fields: dict[str, int] = {}
        for line in text.splitlines():
            key, separator, rest = line.partition(":")
            if not separator:
                continue
            token = rest.split()
            if not token:
                continue
            try:
                fields[key.strip()] = int(token[0])
            except ValueError:
                continue
        total = fields.get("MemTotal")
        if not total:
            return {
                "state": "unknown",
                "reason": f"no MemTotal in {path}",
                "source": str(path),
            }
        available = fields.get("MemAvailable", fields.get("MemFree"))
        return {
            "state": "ok",
            "total_bytes": total * 1024,
            "available_bytes": None if available is None else available * 1024,
            "source": str(path),
        }

    if platform == "darwin":
        total = read_hw_memsize(run=run)
        if total is None:
            return {
                "state": "unknown",
                "reason": "host memory total probe unavailable",
                "source": "hw.memsize",
            }
        return {
            "state": "ok",
            "total_bytes": total,
            "available_bytes": None,
            "source": "hw.memsize",
        }

    return {
        "state": "unknown",
        "reason": f"no host memory probe for platform {platform!r}",
        "source": "host memory probe",
    }


# --- disk --------------------------------------------------------------------------


def _collect_disk(
    home: Path,
    cfg: Config,
    statvfs_fn: Callable[[str], Any],
    read_at: int,
) -> dict[str, Any]:
    home_path = Path(home)
    try:
        vfs = statvfs_fn(str(home_path))
    except FileNotFoundError:
        return envelope(
            "resources.disk",
            value=None,
            state="unreachable",
            source=str(home_path),
            reason=f"home path does not exist: {home_path}",
            code="E_NOT_FOUND",
            read_at=read_at,
        )
    except OSError as exc:
        return envelope(
            "resources.disk",
            value=None,
            state="unknown",
            source=str(home_path),
            reason=f"statvfs failed for {home_path}: {exc}",
            code="E_PARSE",
            read_at=read_at,
        )

    block = vfs.f_frsize or vfs.f_bsize or 0
    total_bytes = vfs.f_blocks * block
    free_bytes = vfs.f_bavail * block
    free_percent = (free_bytes / total_bytes * 100.0) if total_bytes else 0.0
    thresholds = cfg.resources
    below_minimum = free_bytes < thresholds.disk_free_min_bytes or (
        total_bytes > 0 and free_percent < thresholds.min_free_percent
    )
    value = {
        "path": str(home_path),
        "volume_total_bytes": total_bytes,
        "free_bytes": free_bytes,
        "free_percent": round(free_percent, 2),
        "used_bytes": total_bytes - free_bytes,
        "below_minimum": below_minimum,
        "disk_free_min_bytes": thresholds.disk_free_min_bytes,
        "min_free_percent": thresholds.min_free_percent,
    }
    reason = (
        f"{free_bytes} bytes free ({free_percent:.1f}% of {total_bytes}); "
        f"minimum {thresholds.disk_free_min_bytes} bytes / "
        f"{thresholds.min_free_percent:.1f}%"
    )
    if below_minimum:
        reason = "below configured minimum — " + reason
    return envelope(
        "resources.disk",
        value=value,
        state="ok",
        source=str(home_path),
        reason=reason,
        read_at=read_at,
    )


# --- usage -------------------------------------------------------------------------


def _collect_usage(
    home: Path,
    cfg: Config,
    sampled_at: float,
    read_at: int,
    *,
    gate: ProfileGate | None = None,
) -> dict[str, Any]:
    home_path = Path(home)
    gate = ProfileGate.from_config(cfg) if gate is None else gate
    # QA-001: ``<home>/state.db`` is the default profile's database, so its size is
    # profile-attributed data — reported only when ``sessions.allow_profiles`` lists
    # ``"default"``.  The ``profiles/`` bucket is measured only over allowlisted
    # profiles: a denied or ``.deleted`` profile subtree is pruned at the walk, so its
    # bytes are absent from that bucket and from ``total_bytes`` exactly as if it never
    # existed.  ``logs/``, ``cache/`` and the rest of the home stay host-level because
    # they carry no per-profile breakdown.
    root_state_in_scope = gate.allows(DEFAULT_PROFILE)
    if not home_path.exists():
        return envelope(
            "resources.usage",
            value=None,
            state="unreachable",
            source=str(home_path),
            reason=f"home path does not exist: {home_path}",
            code="E_NOT_FOUND",
            read_at=read_at,
        )

    du = _du_cached(
        home_path,
        cfg.resources.du_cache_ttl_s,
        cfg.resources.du_max_entries,
        sampled_at,
        denied=_profile_usage_skip(home_path, gate),
    )
    value: dict[str, Any] = {
        "buckets": du["buckets"],
        "other_bytes": du["other_bytes"],
        "total_bytes": du["total_bytes"],
        "entries": du["entries"],
        "entry_budget": cfg.resources.du_max_entries,
        "partial": du["partial"],
        "cached": du["cached"],
        "state_db_bytes": _file_size(home_path / "state.db") if root_state_in_scope else None,
        "state_db_wal_bytes": (
            _file_size(home_path / "state.db-wal") if root_state_in_scope else None
        ),
        "profile_logs": _profile_log_sizes(home_path / "profiles", gate),
        "skills_usage": _usage_json(home_path / "skills" / ".usage.json"),
    }
    if du["partial"] and du["reason"]:
        value["reason"] = du["reason"]

    if du["entries"] == 0 and du["errors"] and du["total_bytes"] == 0:
        return envelope(
            "resources.usage",
            value=value,
            state="unknown",
            source=str(home_path),
            reason=f"subtree walk could not read any entry: {du['reason']}",
            code="E_PARSE",
            read_at=read_at,
        )

    reason = f"{du['entries']} entries / {du['total_bytes']} bytes; buckets " + ", ".join(
        f"{name}={du['buckets'][name]}" for name in BUCKET_NAMES
    )
    if du["partial"] and du["reason"]:
        reason += f"; partial: {du['reason']}"
    if du["cached"]:
        reason += "; cached"
    return envelope(
        "resources.usage",
        value=value,
        state="ok",
        source=str(home_path),
        reason=reason,
        read_at=read_at,
    )


def _du_cached(
    home: Path,
    ttl_s: int,
    max_entries: int,
    sampled_at: float,
    *,
    denied: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Return the subtree walk, reusing a process-lifetime in-memory result.

    Nothing is written to disk: the cache dies with the process, so a snapshot
    leaves no fleetwatch cache file behind (§7 read-only).
    """
    key = (str(home), max_entries, tuple(sorted(denied)))
    if ttl_s > 0:
        with _DU_CACHE_LOCK:
            cached = _DU_CACHE.get(key)
            if cached is not None and sampled_at - cached[0] < ttl_s:
                result = dict(cached[1])
                result["cached"] = True
                return result
    result = _du_tree(home, max_entries=max_entries, denied=denied)
    result["cached"] = False
    if ttl_s > 0:
        with _DU_CACHE_LOCK:
            _DU_CACHE[key] = (sampled_at, dict(result))
    return result


def _du_tree(
    home: Path, *, max_entries: int, denied: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """Size each top-level bucket with a fair share of a bounded, symlink-safe walk.

    The budget is split evenly across ``profiles/``, ``logs/``, ``cache/`` plus one
    share for everything else, so a huge ``profiles/`` tree cannot starve the smaller
    buckets of their own numbers. Any exhausted share or unreadable directory yields
    ``partial=True`` + a reason; the walk never raises and never follows symlinks.
    """
    share = max(1, max_entries // (len(BUCKET_NAMES) + 1))
    buckets = {name: 0 for name in BUCKET_NAMES}
    entries = 0
    total_bytes = 0
    errors = 0
    partial = False
    reasons: list[str] = []

    for name in BUCKET_NAMES:
        bucket_root = home / name
        if not bucket_root.is_dir():
            # An absent bucket is normal, not an unreadable one: zero, not partial.
            continue
        walked = _walk_subtree(
            bucket_root,
            share,
            skip_top=denied if name == "profiles" else frozenset(),
            label=f"{name}/",
        )
        buckets[name] = walked["bytes"]
        entries += walked["entries"]
        total_bytes += walked["bytes"]
        errors += walked["errors"]
        partial = partial or walked["partial"]
        reasons.extend(walked["reasons"])

    other_budget = max(1, max_entries - share * len(BUCKET_NAMES))
    other = _walk_subtree(home, other_budget, skip_top=frozenset(BUCKET_NAMES), label="other")
    entries += other["entries"]
    total_bytes += other["bytes"]
    errors += other["errors"]
    partial = partial or other["partial"]
    reasons.extend(other["reasons"])

    return {
        "buckets": buckets,
        "other_bytes": other["bytes"],
        "total_bytes": total_bytes,
        "entries": entries,
        "partial": partial,
        "reason": "; ".join(reasons) if reasons else None,
        "errors": errors,
    }


def _walk_subtree(
    root: Path, budget: int, *, skip_top: frozenset[str], label: str
) -> dict[str, Any]:
    """Walk ``root`` charging regular-file bytes, capped at ``budget`` entries."""
    entries = 0
    byte_count = 0
    errors = 0
    partial = False
    reasons: list[str] = []
    capped = False

    def _onerror(exc: OSError) -> None:
        nonlocal errors, partial
        errors += 1
        partial = True
        filename = getattr(exc, "filename", None) or str(exc)
        reasons.append(f"unreadable path: {filename}")

    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False, onerror=_onerror):
        if skip_top and dirpath == str(root):
            dirnames[:] = [name for name in dirnames if name not in skip_top]
        dirnames.sort()
        for name in filenames:
            if entries >= budget:
                partial = True
                capped = True
                reasons.append(
                    f"entry budget reached for {label} ({budget}); subtree size is a lower bound"
                )
                break
            entries += 1
            try:
                info = os.stat(os.path.join(dirpath, name), follow_symlinks=False)
            except OSError:
                errors += 1
                partial = True
                continue
            if not stat.S_ISREG(info.st_mode):
                # Sockets/FIFOs/symlinks are counted as entries, never opened or
                # followed: charging them a size would be fiction.
                continue
            byte_count += info.st_size
        if capped:
            break

    return {
        "bytes": byte_count,
        "entries": entries,
        "errors": errors,
        "partial": partial,
        "reasons": reasons,
    }


def _file_size(path: Path) -> int | None:
    """Regular-file size, or ``None`` when the optional artifact is absent."""
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return info.st_size if stat.S_ISREG(info.st_mode) else None


def _profile_log_sizes(profiles_dir: Path, gate: ProfileGate | None = None) -> dict[str, int]:
    """Per-profile ``logs/`` footprint; unreadable and hidden profiles are omitted."""
    sizes: dict[str, int] = {}
    try:
        profiles = sorted(os.scandir(profiles_dir), key=lambda entry: entry.name)
    except OSError:
        return sizes
    for profile in profiles:
        if gate is not None and not gate.allows(profile.name):
            # A hidden profile's log footprint is not measured, so it cannot appear as
            # a key or shift the totals.
            continue
        try:
            if not profile.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        total = 0
        logs_dir = os.path.join(profile.path, "logs")
        for dirpath, dirnames, filenames in os.walk(logs_dir, followlinks=False, onerror=None):
            dirnames.sort()
            for name in filenames:
                size = _file_size(Path(dirpath) / name)
                if size is not None:
                    total += size
        sizes[profile.name] = total
    return sizes


def _usage_json(path: Path) -> dict[str, Any]:
    """Describe ``skills/.usage.json`` without trusting or echoing its contents."""
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return {"present": False}
    if not stat.S_ISREG(info.st_mode):
        return {"present": False}
    summary: dict[str, Any] = {
        "present": True,
        "bytes": info.st_size,
        "mtime": int(info.st_mtime),
    }
    if info.st_size > _USAGE_JSON_MAX_BYTES:
        summary["parsed"] = False
        return summary
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        summary["parsed"] = False
        return summary
    summary["parsed"] = True
    if isinstance(payload, dict):
        summary["entries"] = len(payload)
    elif isinstance(payload, list):
        summary["entries"] = len(payload)
    return summary


# --- ps seam -----------------------------------------------------------------------


def _gateway_live_pids(gateway: dict[str, Any] | None) -> list[int]:
    """The live gateway pids already resolved by ``core.gateway`` (§5.1 topology)."""
    if not isinstance(gateway, dict):
        return []
    topology = gateway.get("gateway.topology")
    if not isinstance(topology, dict):
        return []
    value = topology.get("value")
    if not isinstance(value, dict):
        return []
    raw = value.get("live_pids")
    if not isinstance(raw, (list, tuple)):
        return []
    pids = {
        item for item in raw if isinstance(item, int) and not isinstance(item, bool) and item > 0
    }
    return sorted(pids)


def _ps_stats(pids: Sequence[int], run: RunFn) -> tuple[list[dict[str, Any]], str | None]:
    """Read ``pid``/``rss``/``%cpu`` for ``pids`` through the shared seam."""
    if not pids:
        return [], None
    argv = [*_PS_STATS_ARGV, ",".join(str(pid) for pid in pids)]
    returncode, output = run(argv)
    if returncode != 0:
        return [], f"ps exited {returncode}"
    wanted = set(pids)
    rows: list[dict[str, Any]] = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            rss_kb = int(parts[1])
            cpu_percent = float(parts[2])
        except ValueError:
            continue
        if pid not in wanted or rss_kb < 0:
            continue
        rows.append({"pid": pid, "rss_kb": rss_kb, "cpu_percent": cpu_percent})
    if output.strip() and not rows:
        return [], "ps output unparsable"
    return rows, None
