"""Sandbox profiles, gate policies, the credential sweep and the session-artifact scrub (R0-012).

Standard library only: the worker image copies this file and runs `python3 -I sandbox.py sweep ...` inside the
sandbox, so the in-sandbox evidence and the controller's own check use the same code.
"""

import argparse
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROFILES = Path("infra/devsandbox/profiles")
GATE_POLICIES = Path("infra/devsandbox/gate-policies")
UNSANDBOXED = "none-unsandboxed"
# The launcher's credential mode for each CredentialClass value (this file cannot import the enum: see above). A class
# without an entry has no mode, so it cannot launch.
CREDENTIAL_MODES: Mapping[str, str] = {"API": "api", "OPERATOR_SUBSCRIPTION": "subscription"}
_REF = re.compile(r"^([a-z0-9-]+)@([1-9][0-9]*)$")

# Environment variable names a worker must never see: development credentials reach the model provider through
# the egress proxy or the harness login, never through the worker's environment (ADR-0027, ADR-0042).
SENSITIVE_ENV = re.compile(
    r"TOKEN|SECRET|PASSW|API_?KEY|CREDENTIAL|PRIVATE_?KEY|SESSION|COOKIE|AUTH|^AWS_|^GH_|^GITHUB_|^PG|^DATABASE_URL$"
    r"|^PRESENCE_DB_|^DOCKER_HOST$|^SSH_AUTH_SOCK$",
    re.IGNORECASE,
)
SENSITIVE_VALUE = re.compile(
    r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}|\bya29\.[0-9A-Za-z_-]+|\b1//[0-9A-Za-z_-]{20,}"
    r"|(?<=://)[^/\s:@]+:[^/\s@]+@"
)
# File names that hold credentials. Matched against the path relative to each swept root.
CREDENTIAL_FILES = re.compile(
    r"(^|/)(\.ssh/id_[^/]*|[^/]*\.pem|[^/]*\.key|\.netrc|\.git-credentials|\.pgpass|\.env(\.(?!example$|sample$|template$)[^/]*)?"
    r"|\.aws/credentials|\.docker/config\.json|\.config/gh/hosts\.yml|\.claude/\.credentials\.json"
    r"|\.config/gcloud/[^/]*credentials[^/]*|\.kube/config|\.npmrc|\.pypirc)$"
)
DOCKER_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock", "/run/containerd/containerd.sock")
SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".mypy_cache", ".ruff_cache", ".next"}


class SandboxError(Exception):
    pass


@dataclass(frozen=True, kw_only=True)
class GatePolicy:
    revision: int
    commands: Sequence[Sequence[str]]
    timeout_seconds: float = 3600


def parse_ref(ref: str) -> tuple[str, int]:
    match = _REF.match(ref)
    if not match:
        raise SandboxError(f"bad_ref:{ref}")
    return match[1], int(match[2])


def _load(directory: Path, ref: str) -> dict[str, Any]:
    name, revision = parse_ref(ref)
    path = directory / f"{name}.v{revision}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SandboxError(f"unreadable:{path}") from e
    if not isinstance(data, dict) or data.get("id") != name or data.get("revision") != revision:
        raise SandboxError(f"id_mismatch:{path}")  # the file name is the reference; its content must agree
    return data


_LIMIT_ERRORS = (
    AttributeError,
    KeyError,
    TypeError,
    ValueError,
)  # named: this file must parse on the image's Python 3.12


def load_profile(repo: Path, ref: str) -> dict[str, Any]:
    """The profile file at `ref`, checked for the properties a run relies on (schema: sandbox-profile)."""
    from presence_core.devctl.contracts import Limits  # here only: the worker image has this file without the package

    p = _load(repo / PROFILES, ref)
    net = p.get("network") or {}
    try:
        # Every limit is written out, as the schema requires: a missing one must not fall back to a default.
        limits_ok = p["limits"].keys() == Limits.__dataclass_fields__.keys() and bool(Limits(**p["limits"]))
    except _LIMIT_ERRORS:
        limits_ok = False
    bad = [
        k
        for k, ok in {
            "runtime": p.get("runtime") == "runsc",
            "read_only_root": p.get("read_only_root") is True,
            "docker_socket": p.get("docker_socket") is False,
            "network": net.get("mode") == "egress-proxy" and bool(net.get("allow_hosts")),
            "harness_login_path": str(p.get("harness_login_path", "")).startswith("/"),
            "limits": limits_ok,
        }.items()
        if not ok
    ]
    if bad:
        raise SandboxError("profile_invalid:" + ",".join(bad))
    return p


def load_gate_policy(repo: Path, ref: str) -> GatePolicy:
    p = _load(repo / GATE_POLICIES, ref)
    commands = p.get("commands")
    if not commands or not all(
        isinstance(c, list) and c and all(isinstance(a, str) and a for a in c) for c in commands
    ):
        raise SandboxError(f"policy_invalid:{ref}")
    return GatePolicy(
        revision=p["revision"], commands=tuple(tuple(c) for c in commands), timeout_seconds=p["timeout_seconds"]
    )


def build_worker_command(
    launcher: Sequence[str], harness: Sequence[str], credential_class: str, attempt: str = ""
) -> list[str]:
    """The worker's argv up to the harness's own arguments. Without a launcher the harness runs on the host (tests)."""
    if not launcher:
        return list(harness)
    mode = ["--credential-class", CREDENTIAL_MODES[credential_class], *attempt_args(attempt)]
    return [*launcher, "worker", *mode, "--", *harness]


def attempt_args(attempt: str, *, unlabelled: bool = False) -> list[str]:
    """Names the launch a container belongs to, so that stopping one launch never reaches another (B1)."""
    if unlabelled:
        return ["--unlabelled"]
    return ["--attempt", attempt] if attempt else []


def credential_sweep(
    env: Mapping[str, str],
    roots: Iterable[Path],
    login_path: str | None = None,
    sockets: Iterable[str] = DOCKER_SOCKETS,
) -> list[str]:
    """Credentials a worker could reach. Empty means clean. The harness login at `login_path` is the only exemption.

    Fails closed: a root that cannot be walked is a finding, not a pass.
    """
    findings = [f"env:{k}" for k, v in env.items() if SENSITIVE_ENV.search(k) or SENSITIVE_VALUE.search(v or "")]
    exempt = os.path.realpath(login_path) if login_path else None
    for root in roots:
        root = Path(root)
        if not root.exists():
            continue
        for path in _walk(root, findings):
            rel = path.relative_to(root).as_posix()
            if CREDENTIAL_FILES.search(rel) and os.path.realpath(path) != exempt:
                findings.append(f"file:{path}")
    for sock in sockets:
        try:
            if stat.S_ISSOCK(os.stat(sock).st_mode) and os.access(sock, os.R_OK | os.W_OK):
                findings.append(f"socket:{sock}")
        except OSError:
            continue
    return sorted(set(findings))


def _walk(root: Path, findings: list[str]) -> Iterable[Path]:
    def failed(e: OSError) -> None:
        findings.append(f"unreadable:{e.filename}")

    for dirpath, dirnames, filenames in os.walk(root, onerror=failed):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            yield Path(dirpath) / name


# What Claude Code may carry from one session to the next: its transcripts and task lists, as plain data.
_STATE_ALLOWED = re.compile(
    r"history\.jsonl|(?!.*(settings|credential|plugin|hook|mcp))(projects|todos|tasks|sessions)/.+\.jsonl?",
    re.IGNORECASE,
)
# What it writes on its own in any session and resumes without. Dropped before every launch, so none of it can steer
# one: shell snapshots are sourced as scripts and project memory is read as instructions.
# shortcut: names follow the known layout; extend them if a real resume is refused for a harmless new name.
_STATE_DISPOSABLE = re.compile(
    r"(shell-snapshots|session-env|debug|statsig|telemetry|cache|backups|file-history|plans|ide|paste-cache)/.+"
    r"|projects/.+/(memory|tool-results)/.+|tasks/.+/\.(lock|highwatermark)"
    r"|(stats-cache|mcp-needs-auth-cache)\.json"
)


def inspect_state(state: Path) -> tuple[list[Path], list[Path]]:
    """(disposable, unexpected) entries of the worker's persistent harness directory (`claude-state`).

    Unexpected is everything that is not session data: settings, hooks, plugins, scripts, executables, links,
    credentials, and whatever cannot be read.
    """
    if state.is_symlink():
        return [], [state]
    disposable: list[Path] = []
    unexpected: list[Path] = []
    if not state.exists():
        return disposable, unexpected
    for dirpath, dirnames, filenames in os.walk(state, onerror=lambda e: unexpected.append(Path(e.filename))):
        for name in [*dirnames, *filenames]:
            path = Path(dirpath) / name
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            rel = path.relative_to(state).as_posix()
            if not stat.S_ISREG(info.st_mode):
                unexpected.append(path)
            elif _STATE_DISPOSABLE.fullmatch(rel):
                disposable.append(path)
            elif rel == ".credentials.json" and info.st_size == 0:
                continue  # the mount point Docker creates for the read-only login
            elif info.st_mode & 0o111 or not _STATE_ALLOWED.fullmatch(rel):
                unexpected.append(path)
    return disposable, sorted(unexpected)


_TEXT_ERRORS = (OSError, UnicodeDecodeError)


def scrub_artifacts(session_dir: Path, redact: Callable[[Any], tuple[Any, int]]) -> dict[str, int]:
    """Re-redact every session artifact in place and return the hits per file (E-036, E-087).

    The adapters already redact what they write; this catches what the harness itself wrote into the session
    directory (its own transcript, tool output) before anything leaves the run.
    """
    hits: dict[str, int] = {}
    if not session_dir.exists():
        return hits
    for path in sorted(p for p in session_dir.rglob("*") if p.is_file() and not p.is_symlink()):
        try:
            text = path.read_text(encoding="utf-8")
        except _TEXT_ERRORS:
            # Fail closed (review M6): unreadable/binary artifacts cannot be verified clean, so remove them or fail.
            rel = path.relative_to(session_dir).as_posix()
            try:
                path.unlink()
            except OSError as exc:
                raise SandboxError(f"cannot scrub or remove unreadable artifact: {rel}") from exc
            hits[f"removed_unreadable:{rel}"] = 1
            continue
        clean, n = redact(text)
        if n:
            path.write_text(clean, encoding="utf-8")
            hits[path.relative_to(session_dir).as_posix()] = n
    return hits


def main(argv: list[str] | None = None) -> int:
    """`sandbox.py sweep --login PATH ROOT...`: run the sweep inside the sandbox and print JSON evidence."""
    parser = argparse.ArgumentParser(prog="sandbox.py")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sweep = sub.add_parser("sweep")
    sweep.add_argument("--login")
    sweep.add_argument("roots", nargs="*", type=Path)
    args = parser.parse_args(argv)
    findings = credential_sweep(os.environ, args.roots, args.login)
    print(json.dumps({"check": "credential_sweep", "ok": not findings, "findings": findings}))
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
