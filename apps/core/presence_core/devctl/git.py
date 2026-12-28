"""Git operations for the controller: pinning, worktrees, the worker's diff, verification and candidates.

Every call runs the `git` on PATH without a shell. The worker's own commits and index are ignored: its result
is the diff of its working tree against the pinned start commit, re-applied in a clean verification worktree.
`changed_files` and `worker_diff` need a born repository: without a commit there is no HEAD to read and they raise
GitError. A run's workspace always has one, because it is a worktree of the pinned commit.
"""

import fnmatch
import hashlib
import os
import stat
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

from presence_core.devctl.sandbox import SKIP_DIRS

PROTECTED_FILE = ".github/protected-paths"
# Harness control directories and everything in them, checked whatever the repository's own list says.
CONTROL_PATHS = tuple(
    f"{prefix}{name}{suffix}"
    for name in (".claude", ".codex", ".prime")
    for prefix in ("", "*/")
    for suffix in ("", "/*")
)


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


def _worktree_pointer_ok(repo: Path, workspace: Path) -> bool:
    """True if `.git` is still the pointer `git worktree add` wrote: a file naming this repository's own entry."""
    pointer = workspace / ".git"
    try:
        if not stat.S_ISREG(pointer.lstat().st_mode):
            return False
        gitdir = workspace / pointer.read_text().removeprefix("gitdir: ").rstrip("\n")
        common = os.path.realpath(repo / run(repo, "rev-parse", "--git-common-dir").decode().strip())
        linked = gitdir / (gitdir / "gitdir").read_text().rstrip("\n")
        return Path(os.path.realpath(gitdir)).parent == Path(common, "worktrees") and linked.samefile(pointer)
    except OSError, ValueError:
        return False


def _same_as_commit(path: Path, info: os.stat_result, blob: tuple[str, str] | None) -> bool:
    link = stat.S_ISLNK(info.st_mode)
    if blob is None or not (link or stat.S_ISREG(info.st_mode)) or link != (blob[0] == "120000"):
        return False
    data = os.fsencode(os.readlink(path)) if link else path.read_bytes()
    algorithm = "sha256" if len(blob[1]) == 64 else "sha1"  # git object IDs, not a security boundary
    return hashlib.new(algorithm, b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest() == blob[1]


def tampered_on_disk(repo: Path, workspace: Path, commit: str, patterns: Sequence[str]) -> list[str]:
    """Control and protected files on disk that are not what `commit` holds, whether git ignores them or not.

    Reads the directory tree itself: `git add` skips ignored files such as .claude/settings.local.json, and running
    git in the workspace first would obey a `.git` the worker planted. Deleted files are the diff's job. Also
    reported: links that leave the workspace, links that stand in for a protected directory (their target would be
    read under the protected name), any planted `.git`, and what cannot be read.
    shortcut: dependency and cache directories (SKIP_DIRS) are not searched for protected names or links, because
    installed packages ship both; search them if a harness ever reads its configuration from there.
    shortcut: a link that `commit` itself holds is accepted without protecting its target; this repository commits
    none, so protect the target too before committing one at a control path.
    """
    tree: dict[str, tuple[str, str]] = {}
    for item in _nul_paths(run(repo, "ls-tree", "-r", "-z", commit)):
        meta, name = item.split("\t", 1)
        tree[name] = (meta.split()[0], meta.split()[2])
    protected = [*patterns, *CONTROL_PATHS]
    root = os.path.realpath(workspace)
    found = [] if _worktree_pointer_ok(repo, workspace) else [".git"]

    def unreadable(e: OSError) -> None:
        found.append(os.path.relpath(e.filename, workspace))

    for dirpath, dirnames, filenames in os.walk(workspace, onerror=unreadable):
        for name in [*dirnames, *filenames]:
            path = Path(dirpath) / name
            rel = path.relative_to(workspace).as_posix()
            if name == ".git":
                if rel != ".git":
                    found.append(rel)
                continue
            if any(part in SKIP_DIRS for part in rel.split("/")) and not matches(rel, CONTROL_PATHS):
                continue
            try:
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    continue
                checked = matches(rel, protected)
                if stat.S_ISLNK(info.st_mode):  # os.walk does not enter it; "dir/" also matches the pattern "dir/*"
                    leaves = not Path(os.path.realpath(path)).is_relative_to(root)
                    checked = checked or leaves or matches(f"{rel}/", protected)
                if checked and not _same_as_commit(path, info, tree.get(rel)):
                    found.append(rel)
            except OSError:
                found.append(rel)
        dirnames[:] = [d for d in dirnames if d != ".git"]
    return sorted(set(found))


def add_worktree(repo: Path, path: Path, commit: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    run(repo, "worktree", "add", "--detach", str(path), commit)


def remove_worktree(repo: Path, path: Path) -> None:
    if path.exists():
        run(repo, "worktree", "remove", "--force", str(path))
    run(repo, "worktree", "prune")


@contextmanager
def _temp_index(workspace: Path) -> Iterator[dict[str, str]]:
    """Stage the working tree into a private index file so concurrent inspections never race on index.lock."""
    with tempfile.TemporaryDirectory(prefix="presence-git-idx-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        run(workspace, "read-tree", "HEAD", env=env)
        run(workspace, "add", "--all", env=env)
        yield env


def _nul_paths(raw: bytes) -> list[str]:
    """Decode `-z` NUL-delimited git paths so non-ASCII filenames are never quoted (review M2)."""
    return [item.decode("utf-8", errors="surrogateescape") for item in raw.split(b"\0") if item]


def changed_files(workspace: Path, base: str = "HEAD") -> list[str]:
    with _temp_index(workspace) as env:
        return _nul_paths(run(workspace, "diff", "--cached", "--name-only", "--no-renames", "-z", base, env=env))


def worker_diff(workspace: Path, start_commit: str) -> tuple[bytes, list[str]]:
    """The worker's whole change against the pinned commit, including anything it committed itself."""
    with _temp_index(workspace) as env:
        files = _nul_paths(
            run(workspace, "diff", "--cached", "--name-only", "--no-renames", "-z", start_commit, env=env)
        )
        return run(workspace, "diff", "--cached", "--text", "--binary", "--no-renames", start_commit, env=env), files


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
