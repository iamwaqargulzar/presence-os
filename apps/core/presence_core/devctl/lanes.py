"""Lease serialization: no two active runs may edit the same paths (E-028) or migrate the same schema (E-029).

Allowed paths are `fnmatchcase` patterns, as in `git.matches`: `*` also crosses `/`. Every doubt counts as a
conflict: a run that waits needlessly is cheaper than two workers that collide.
"""

import glob
import posixpath
import re
import subprocess
from collections.abc import Iterable, Sequence
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path
from typing import Any

from django.db import connections, transaction

from presence_core.devctl import git
from presence_core.devctl.contracts import LEASED_STATES, State
from presence_core.devctl.models import DevelopmentRun, TaskLease

LEASE_LANE_LOCK_NAME = "presence_devctl_lease_lanes"
SCHEMA_LANE = "schema:public"
DEFAULT_MIGRATION_GLOBS = (
    "apps/core/presence_core/migrations/*",
    "apps/core/presence_core/identity/migrations/*",
    "infra/postgres/*",
)
MAX_PATTERN_LENGTH = 256  # bounds the matcher's table; a longer pattern counts as overlapping everything
# Possessive quantifiers, as fnmatch scans: a leading "]" is literal, and an unclosed "[" falls through to ".".
_TOKEN = re.compile(r"\*|\[!?+\]?+[^\]]*+\]|.", re.S)
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# Paused runs keep a workspace, perhaps with a half-written migration, that a requeue picks up again.
RESUMABLE_STATES = (State.BUDGET_EXHAUSTED, State.BLOCKED, State.ORPHANED)


class LaneConflict(Exception):
    """Another run holds an overlapping path or the same migration lane; this run waits in READY."""

    def __init__(self, reason: str) -> None:
        self.reason = reason[:200]  # DevelopmentRun.state_reason
        super().__init__(self.reason)


class StaleMigrationBase(Exception):
    """A migration merged after this run was pinned; the run must be submitted again on the new base."""

    def __init__(self, reason: str) -> None:
        self.reason = reason[:200]  # DevelopmentRun.state_reason
        super().__init__(self.reason)


def validate_allowed_paths(allowed_paths: object) -> list[str]:
    """The patterns as a list. ValueError unless they are a non-empty sequence of non-blank strings without NUL."""
    if isinstance(allowed_paths, str | bytes) or not isinstance(allowed_paths, Sequence) or not allowed_paths:
        raise ValueError("allowed_paths must be a non-empty list of patterns")
    if any(not isinstance(p, str) or not p.strip() or "\0" in p for p in allowed_paths):
        raise ValueError("every allowed path must be a non-blank string without NUL")
    return list(allowed_paths)


@lru_cache(maxsize=4096)
def _share_char(a: str, b: str) -> bool:
    """True if one character matches both tokens. A token's matches only change at, or just after, a character it
    names, so those characters (and the lowest one) stand for all of Unicode."""
    points = {0} | {min(ord(c) + step, 0x10FFFF) for c in a + b for step in (0, 1)}
    return any(fnmatchcase(chr(p), a) and fnmatchcase(chr(p), b) for p in points)


def _intersect(pattern_a: str, pattern_b: str) -> bool:
    a, b = _TOKEN.findall(pattern_a), _TOKEN.findall(pattern_b)
    if not a or not b:
        return False  # an empty pattern matches only the empty string, which is no path
    below: list[bool] = []
    for i in range(len(a), -1, -1):
        row = [False] * (len(b) + 1)  # row[j]: a[i:] and b[j:] match a common string; `below` is the row for i + 1
        for j in range(len(b), -1, -1):
            if i == len(a) and j == len(b):
                row[j] = True
            elif i < len(a) and a[i] == "*":
                row[j] = below[j] or (j < len(b) and row[j + 1] and _share_char(a[i], b[j]))
            elif j < len(b) and b[j] == "*":
                row[j] = row[j + 1] or (i < len(a) and below[j] and _share_char(a[i], b[j]))
            elif i < len(a) and j < len(b):
                row[j] = below[j + 1] and _share_char(a[i], b[j])
        below = row
    return below[0]


def patterns_intersect(pattern_a: str, pattern_b: str) -> bool:
    """True if any non-empty string matches both `fnmatchcase` patterns, or if a pattern is too long to check."""
    if max(len(pattern_a), len(pattern_b)) > MAX_PATTERN_LENGTH:
        return True
    return any(
        _intersect(a, b)
        for a in {pattern_a, pattern_a.replace("\\", "/")}
        for b in {pattern_b, pattern_b.replace("\\", "/")}
    )


def paths_overlap(paths_a: Sequence[str], paths_b: Sequence[str]) -> bool:
    """True if one file can match both lists. An empty or malformed list overlaps everything."""
    try:
        valid_a, valid_b = validate_allowed_paths(paths_a), validate_allowed_paths(paths_b)
    except ValueError:
        return True
    return any(patterns_intersect(a, b) for a in valid_a for b in valid_b)


def discover_migration_globs(repo: Path | None, commit: str | None) -> tuple[str, ...]:
    """The known migration directories, plus every `migrations` directory (or symlink target) in `commit`.

    Raises GitError if the tree cannot be read or contains an unsafe or chained `migrations` symlink:
    guessing would silently drop a migration directory from the lane.
    """
    found: set[str] = set()
    if repo is not None and commit:
        entries = git.run(repo, "ls-tree", "-r", "-z", commit).split(b"\0")
        symlinks: dict[str, str] = {}
        migration_symlinks: list[tuple[str, str]] = []
        for entry in entries:
            if not entry or b"\t" not in entry:
                continue
            meta, raw_name = entry.split(b"\t", 1)
            parts = meta.decode("ascii", errors="replace").split()
            if len(parts) < 3:
                continue
            mode, sha = parts[0], parts[2]
            name = raw_name.decode("utf-8", errors="surrogateescape")
            norm_name = name.replace("\\", "/")
            segments = [s for s in norm_name.lower().split("/") if s not in ("", ".")]
            if mode == "120000":
                symlinks[norm_name] = sha
                if "migrations" in segments:
                    migration_symlinks.append((norm_name, sha))
                continue
            parents = name.split("/")[:-1]
            if "migrations" in parents:
                found.add(glob.escape("/".join(parents[: parents.index("migrations") + 1])) + "/*")
        for norm_name, sha in migration_symlinks:
            target = git.run(repo, "cat-file", "-p", sha).decode("utf-8", errors="surrogateescape").strip()
            if not target or target.startswith("/"):
                raise git.GitError(f"unsafe migration symlink target: {norm_name}")
            base_dir = posixpath.dirname(norm_name)
            resolved = posixpath.normpath(posixpath.join(base_dir, target) if base_dir else target)
            if resolved in ("", ".", "..") or resolved.startswith("../"):
                raise git.GitError(f"migration symlink escapes repo: {norm_name}")
            # Reject chained symlinks (target itself or any parent prefix is another symlink).
            prefix_parts = resolved.split("/")
            for idx in range(1, len(prefix_parts) + 1):
                if "/".join(prefix_parts[:idx]) in symlinks:
                    raise git.GitError(f"chained migration symlink not allowed: {norm_name}")
            found.add(glob.escape(norm_name))
            found.add(glob.escape(norm_name) + "/*")
            found.add(glob.escape(resolved))
            found.add(glob.escape(resolved) + "/*")
    return tuple(dict.fromkeys((*DEFAULT_MIGRATION_GLOBS, *sorted(found))))


def _discover_all(repo: Path | None, commits: Iterable[str | None]) -> tuple[str, ...]:
    try:
        return tuple(dict.fromkeys(g for commit in commits for g in discover_migration_globs(repo, commit)))
    except git.GitError as e:
        raise LaneConflict("waiting:migration_discovery_failed") from e


def is_migration_path(path: str) -> bool:
    """True if a change to this file can alter the database schema."""
    name = path.replace("\\", "/").lower()
    segments = [segment for segment in name.split("/") if segment not in ("", ".")]
    return "migrations" in segments or name.startswith("infra/postgres/") or name.endswith(".sql")


def _names_migration(pattern: str) -> bool:
    """True if the pattern itself points at migrations or SQL, even in a directory that does not exist yet.

    A broad pattern (`shop/*`) does not count; `undeclared_migration_files` catches what it lets through.
    """
    name = pattern.replace("\\", "/").lower()
    segments = name.split("/")
    return (
        "migrations" in name
        or ".sql" in name
        or any(segment.strip("*?") and patterns_intersect(segment, "migrations") for segment in segments)
        or (patterns_intersect(segments[-1], "*.sql") and not patterns_intersect(segments[-1], "*.py"))
    )


def migration_lanes(
    allowed_paths: Sequence[str], *, migration_globs: Sequence[str] = DEFAULT_MIGRATION_GLOBS
) -> frozenset[str]:
    """The schema lanes these paths can write to. One lane today: every app migrates the `public` schema.

    An empty or malformed list claims it.
    """
    try:
        patterns = validate_allowed_paths(allowed_paths)
    except ValueError:
        return frozenset({SCHEMA_LANE})
    if any(_names_migration(p) or any(patterns_intersect(p, g) for g in migration_globs) for p in patterns):
        return frozenset({SCHEMA_LANE})
    return frozenset()


def undeclared_migration_files(
    changed_files: Sequence[str],
    allowed_paths: Sequence[str],
    *,
    repo: Path | None = None,
    commit: str | None = None,
) -> list[str]:
    """Migration files changed by a run that never claimed the migration lane, so nothing serialized them.

    Raises LaneConflict if the migration directories at `commit` cannot be read.
    """
    globs = _discover_all(repo, [commit]) if repo is not None and commit else DEFAULT_MIGRATION_GLOBS
    touched = [f for f in changed_files if is_migration_path(f) or any(git.matches(f, [g]) for g in globs)]
    if not touched or migration_lanes(allowed_paths, migration_globs=globs):
        return []
    return touched


def find_lease_conflict(
    run_id: Any,
    allowed_paths: Sequence[str],
    active_runs: Iterable[tuple[Any, Sequence[str]]],
    *,
    migration_globs: Sequence[str] = DEFAULT_MIGRATION_GLOBS,
) -> str | None:
    """Why `run_id` must wait, or None. A shared migration lane is reported before any path overlap."""
    others = sorted(((o, paths) for o, paths in active_runs if str(o) != str(run_id)), key=lambda other: str(other[0]))
    my_lanes = migration_lanes(allowed_paths, migration_globs=migration_globs)
    if my_lanes:
        for other_id, other_paths in others:
            shared = sorted(my_lanes & migration_lanes(other_paths, migration_globs=migration_globs))
            if shared:
                return f"waiting:migration_lane:{shared[0]}:{other_id}"[:200]
    for other_id, other_paths in others:
        if paths_overlap(allowed_paths, other_paths):
            return f"waiting:path_overlap:{other_id}"[:200]
    return None


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    done = subprocess.run(  # noqa: S603 (fixed git argv, no shell)
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],  # noqa: S607
        cwd=repo,
        capture_output=True,
        check=False,
    )
    if done.returncode not in (0, 1):
        raise git.GitError(done.stderr.decode(errors="replace")[-300:])
    return done.returncode == 0


def _require_merged(run: DevelopmentRun, other: DevelopmentRun, lane: str, repo: Path | None) -> None:
    """Raise unless `other`'s migration is merged into the base and `run` was pinned after that merge."""
    candidate = other.result.get("candidate") if isinstance(other.result, dict) else None
    commit = candidate.get("commit") if isinstance(candidate, dict) else None
    unmerged = LaneConflict(f"waiting:migration_unmerged:{lane}:{other.id}")
    if repo is None or not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise unmerged
    try:
        merged = _is_ancestor(repo, commit, run.base_ref)
        in_start = merged and _is_ancestor(repo, commit, run.start_commit)
    except git.GitError as e:
        raise LaneConflict(f"waiting:migration_ancestry_error:{other.id}") from e
    if merged and not in_start:
        raise StaleMigrationBase(f"migration_base_stale:{other.id}")
    # Another run of the same task is an alternative to its unmerged candidate, not a second migration beside it.
    if not merged and other.task_id != run.task_id:
        raise unmerged


def check_migration_base(
    run: DevelopmentRun, repo: Path | None, *, migration_globs: Sequence[str] | None = None
) -> None:
    """Reject a migration run pinned before any migration change now present on its base ref."""
    if repo is None:
        raise LaneConflict("waiting:migration_base_check_failed")
    globs = (
        tuple(migration_globs) if migration_globs is not None else _discover_all(repo, [run.start_commit, run.base_ref])
    )
    if not migration_lanes(run.allowed_paths, migration_globs=globs):
        return
    try:
        changed = git.run(repo, "diff", "--name-only", "--no-renames", "-z", f"{run.start_commit}..{run.base_ref}")
    except git.GitError as e:
        raise LaneConflict("waiting:migration_base_check_failed") from e
    for raw_path in changed.split(b"\0"):
        if not raw_path:
            continue
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if is_migration_path(path) or any(git.matches(path, [g]) for g in globs):
            raise StaleMigrationBase("migration_base_stale")


def check_and_lock_lanes(run: DevelopmentRun, *, repo: Path | None = None) -> None:
    """Raise LaneConflict if another run blocks this one, or StaleMigrationBase if it must be submitted again.

    Call it in the transaction that creates the lease: the lock lasts until that commits, so two controllers cannot
    both see a free lane.
    """
    connection = connections["default"]
    if not connection.in_atomic_block:
        raise transaction.TransactionManagementError("check_and_lock_lanes needs transaction.atomic()")
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [LEASE_LANE_LOCK_NAME])
    run = DevelopmentRun.objects.get(id=run.id)  # the stored row decides, not the caller's copy
    # Preserve lease_held when the row exists; state-only holders below cover missing rows.
    if TaskLease.objects.filter(task_id=run.task_id, released_at__isnull=True).exists():
        raise LaneConflict("lease_held")
    # An expired lease still blocks: its worker may be alive until recovery releases it. Leases on the same task
    # are handled above by the one-active-lease guard.
    leases = TaskLease.objects.filter(released_at__isnull=True).exclude(task_id=run.task_id).select_related("run")
    # Read in this order: a run that pauses or finishes meanwhile only moves to a later list, so none is missed.
    active_by_id = {str(lease.run_id): lease.run for lease in leases}
    peers = DevelopmentRun.objects.exclude(id=run.id).order_by("id")
    # A run in a leased state still owns its lane even when a failed takeover lost or released its lease row.
    for holder in peers.filter(state__in=LEASED_STATES):
        active_by_id[str(holder.id)] = holder
    active = list(active_by_id.values())
    # Recovery and requeue leave the workspace in place. It remains a holder; stale-base blocks are exempt.
    paused = [
        r
        for r in peers
        if bool(r.workspace_path)
        and (r.state == State.READY or (r.state in RESUMABLE_STATES and r.task_id != run.task_id))
        and not r.state_reason.startswith("migration_base_stale")
    ]
    # shortcut: STAGING_READY runs are not checked; include them when R0-010 adds the promotion that creates them.
    candidates = list(peers.filter(state=State.MERGE_CANDIDATE))
    globs = _discover_all(repo, sorted({r.start_commit for r in (run, *active, *paused, *candidates)}))
    my_lanes = migration_lanes(run.allowed_paths, migration_globs=globs)
    reason = find_lease_conflict(
        run.id, run.allowed_paths, [(other.id, other.allowed_paths) for other in active], migration_globs=globs
    )
    if reason:
        raise LaneConflict(reason)
    for other in (*paused, *candidates):
        for lane in sorted(my_lanes & migration_lanes(other.allowed_paths, migration_globs=globs)):
            if (
                other.state == State.READY
                and bool(run.workspace_path)
                and (other.created_at, other.id) > (run.created_at, run.id)
            ):
                continue
            if other.state != State.MERGE_CANDIDATE:
                raise LaneConflict(f"waiting:migration_lane:{lane}:{other.id}")
            _require_merged(run, other, lane, repo)
    if my_lanes:
        check_migration_base(run, repo, migration_globs=globs)
