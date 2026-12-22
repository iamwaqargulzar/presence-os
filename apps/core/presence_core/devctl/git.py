"""Git operations for the controller: pinning, worktrees, the worker's diff, verification and candidates.

Every call runs the `git` on PATH without a shell. The worker's own commits and index are ignored: its result
is the diff of its working tree against the pinned start commit, re-applied in a clean verification worktree.
"""

import fnmatch
import hashlib
import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

PROTECTED_FILE = ".github/protected-paths"


class GitError(Exception):
    pass


# Disable hooks, fsmonitor, custom ssh and smudge/clean filters so a worker cannot hijack host git (review B2).
SAFE_GIT_FLAGS = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.sshCommand=false",
    "-c",
    "filter.lfs.process=false",
)


def run(cwd: Path, *args: str, stdin: bytes | None = None, env: Mapping[str, str] | None = None) -> bytes:
    done = subprocess.run(  # noqa: S603 (fixed git argv, no shell)
        ["git", *SAFE_GIT_FLAGS, *args],  # noqa: S607 (git from PATH, like every gate)
        cwd=cwd,
        input=stdin,
        capture_output=True,
        env={**os.environ, **(env or {})},
        check=False,
    )
    if done.returncode:
        raise GitError(f"git {args[0]} exited {done.returncode}: {done.stderr.decode(errors='replace')[-300:]}")
    return done.stdout


def rev_parse(repo: Path, ref: str) -> str:
    return run(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()


def show(repo: Path, commit: str, path: str) -> bytes | None:
    try:
        return run(repo, "show", f"{commit}:{path}")
    except GitError:
        return None


def sha256_at(repo: Path, commit: str, path: str) -> str | None:
    content = show(repo, commit, path)
    return None if content is None else hashlib.sha256(content).hexdigest()


def authority_revision(repo: Path, commit: str) -> dict[str, str | None]:
    """Object IDs of the ADR tree and the agent constitution at `commit` (the authority the run was pinned to)."""
    out: dict[str, str | None] = {}
    for name, path in (("adrs_tree", "docs/adrs"), ("agents_md", "AGENTS.md")):
        try:
            out[name] = run(repo, "rev-parse", f"{commit}:{path}").decode().strip()
        except GitError:
            out[name] = None
    return out


def protected_patterns(repo: Path, commit: str) -> list[str]:
    """Protected-path patterns as of the pinned commit, so a worker cannot loosen them for its own run."""
    text = (show(repo, commit, PROTECTED_FILE) or b"").decode()
    return [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]


def matches(path: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


def add_worktree(repo: Path, path: Path, commit: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    run(repo, "worktree", "add", "--detach", str(path), commit)


def remove_worktree(repo: Path, path: Path) -> None:
    if path.exists():
        run(repo, "worktree", "remove", "--force", str(path))
    run(repo, "worktree", "prune")


def _stage(workspace: Path) -> None:
    run(workspace, "add", "--all")


def _nul_paths(raw: bytes) -> list[str]:
    """Decode `-z` NUL-delimited git paths so non-ASCII filenames are never quoted (review M2)."""
    return [item.decode("utf-8", errors="surrogateescape") for item in raw.split(b"\0") if item]


def changed_files(workspace: Path, base: str = "HEAD") -> list[str]:
    _stage(workspace)
    return _nul_paths(run(workspace, "diff", "--cached", "--name-only", "--no-renames", "-z", base))


def worker_diff(workspace: Path, start_commit: str) -> tuple[bytes, list[str]]:
    """The worker's whole change against the pinned commit, including anything it committed itself."""
    _stage(workspace)
    files = _nul_paths(run(workspace, "diff", "--cached", "--name-only", "--no-renames", "-z", start_commit))
    return run(workspace, "diff", "--cached", "--binary", "--no-renames", start_commit), files


def apply(worktree: Path, diff: bytes) -> None:
    if diff:
        run(worktree, "apply", "--index", "--whitespace=nowarn", stdin=diff)


def commit_candidate(worktree: Path, branch: str, message: str, env: Mapping[str, str] | None = None) -> str:
    """Commit the verified change as the global git identity and point `branch` at it."""
    run(worktree, "commit", "--allow-empty", "-m", message, env=env)
    head = run(worktree, "rev-parse", "HEAD").decode().strip()
    run(worktree, "branch", "--force", branch, head)
    return head


def conflicts(repo: Path, base_ref: str, candidate: str) -> bool:
    """True if the candidate no longer merges cleanly into the current base."""
    done = subprocess.run(  # noqa: S603 (fixed git argv, no shell)
        ["git", "merge-tree", "--write-tree", base_ref, candidate],  # noqa: S607
        cwd=repo,
        capture_output=True,
        check=False,
    )
    if done.returncode not in (0, 1):
        raise GitError(done.stderr.decode(errors="replace")[-300:])
    return done.returncode == 1
