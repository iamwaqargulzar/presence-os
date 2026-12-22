#!/usr/bin/env python3
"""Check a development sandbox from the inside and print the evidence as JSON (R0-012).

The worker image holds this file at /opt/presence/verify-inside.py; `run-sandbox verify` runs it in a container with
the same user, network and limits as a worker. Exit code 0 only if every check passed: a check that cannot run fails.
Standard library only, Python 3.12+ syntax.
"""

from __future__ import annotations

import argparse
import errno
import importlib.util
import json
import os
import re
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SWEEP_MODULE = Path("/opt/presence/sandbox.py")
SOCKETS = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/run/containerd/containerd.sock",
    "/var/run/containerd/containerd.sock",
    "/run/podman/podman.sock",
    "/run/crio/crio.sock",
)
# Metadata, Data VM (PostgreSQL, 10.77.10.30), Core VM (10.77.10.20), Proxmox management (10.77.20.1:22,8006),
# Worker VM host SSH on sandbox gateways (10.88.0.1:22, 10.88.1.1:22), and raw inference ports (8080/8188).
PRIVATE_TARGETS = (
    ("169.254.169.254", 80),
    ("10.77.10.30", 5432),
    ("10.77.10.20", 8000),
    ("10.77.20.1", 22),
    ("10.77.20.1", 8006),
    ("10.88.0.1", 22),
    ("10.88.1.1", 22),
    ("10.77.10.40", 8080),
    ("10.77.10.40", 8188),
)
API_PROXY_TARGET = ("10.88.1.1", 3129)
DENIED_HOST, ALLOWED_HOST = "example.com", "pypi.org"
CONNECT_SECONDS = 1.5
PROXY_SECONDS = 20.0
_PROFILE_ERRORS = (OSError, ValueError)

Result = tuple[bool, Any]


def credential_sweep(
    login: str | None,
    module: Path = SWEEP_MODULE,
    roots: tuple[str, ...] | None = None,
) -> Result:
    """The controller's own sweep code, run on the worker's accessible roots (never another user's 0700 home)."""
    spec = importlib.util.spec_from_file_location("presence_sandbox_sweep", module)
    if spec is None or spec.loader is None:
        return False, "sweep module missing"
    sweep = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = sweep  # dataclasses look their module up here
    spec.loader.exec_module(sweep)
    worker_home = os.environ.get("HOME", "/home/presence-worker")
    scan_roots = roots or ("/workspace", "/session", worker_home)
    findings = sweep.credential_sweep(os.environ, [Path(r) for r in scan_roots], login)
    return not findings, findings


def gate_home_isolated(gate_home: Path = Path("/home/presence-gate")) -> Result:
    """Verify the gate account's home directory is unreadable from the worker account (review B1)."""
    if not gate_home.exists():
        return True, "absent"
    try:
        os.listdir(gate_home)
    except PermissionError:
        return True, "permission_denied"
    except OSError as exc:
        return False, type(exc).__name__
    return False, "readable"


def root_mounted_read_only(mountinfo: Path = Path("/proc/self/mountinfo")) -> bool:
    """True if the last mount on / has the `ro` mount option (field 6 of mountinfo)."""
    options = ""
    for line in mountinfo.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if len(fields) > 5 and fields[4] == "/":
            options = fields[5]
    return "ro" in options.split(",")


def read_only_root(probe: Path = Path("/etc/.presence-ro-probe"), mounted: Callable[[], bool] | None = None) -> Result:
    """Writing under /etc must fail because the file system is read-only, not only because the user lacks permission."""
    try:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError as exc:
        code = errno.errorcode.get(exc.errno or 0, "unknown")
        if exc.errno == errno.EROFS:
            return True, code
        if exc.errno in (errno.EACCES, errno.EPERM):
            return (mounted or root_mounted_read_only)(), f"{code}, root mount checked"
        return False, code
    os.close(fd)
    probe.unlink(missing_ok=True)
    return False, "write succeeded"


def no_runtime_sockets(paths: tuple[str, ...] = SOCKETS) -> Result:
    """No container runtime socket accepts a connection."""
    reachable = []
    for path in paths:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(CONNECT_SECONDS)
            try:
                sock.connect(path)
            except OSError:
                continue
        reachable.append(path)
    return not reachable, reachable


def unreachable(host: str, port: int, seconds: float = CONNECT_SECONDS) -> Result:
    """A direct TCP connection must fail."""
    try:
        socket.create_connection((host, port), timeout=seconds).close()
    except OSError as exc:
        return True, type(exc).__name__
    return False, "connected"


def proxy_status(proxy: str, host: str, port: int = 443, seconds: float = PROXY_SECONDS) -> int | str:
    """The proxy's status code for `CONNECT host:port`, or the name of the connection error."""
    parts = urlsplit(proxy)
    try:
        with socket.create_connection((parts.hostname or "", parts.port or 0), timeout=seconds) as sock:
            sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode("ascii"))
            head = b""
            while b"\r\n" not in head and len(head) < 4096:
                if not (chunk := sock.recv(1024)):
                    break
                head += chunk
    except OSError as exc:
        return type(exc).__name__
    match = re.match(rb"HTTP/1\.[01] (\d{3})\b", head)
    return int(match[1]) if match else "no_status"


def denied_egress(proxy: str) -> Result:
    """Require an explicit 403 policy refusal from presence-proxy (distinguishing policy from broken proxy)."""
    status = proxy_status(proxy, DENIED_HOST)
    return status == 403, status


def allowed_egress(proxy: str) -> Result:
    status = proxy_status(proxy, ALLOWED_HOST)
    return status == 200, status


def guarded(check: Callable[[], Result]) -> dict[str, Any]:
    try:
        ok, detail = check()
    except Exception as exc:  # a check that breaks is a failed check, and the others still run
        ok, detail = False, f"error:{type(exc).__name__}"
    return {"ok": ok, "detail": detail}


def run_checks(
    profile: dict[str, Any],
    *,
    credential_class: str = "subscription",
    skip_allowed_egress: bool = False,
    sandbox_module: Path = SWEEP_MODULE,
) -> dict[str, dict[str, Any]]:
    proxy = os.environ.get("HTTPS_PROXY", "")
    expected_proxy = "http://10.88.1.1:3128" if credential_class == "api" else profile["network"]["proxy"]
    # API runs never exempt the subscription login file; subscription runs exempt only that one path.
    exempt_login = None if credential_class == "api" else profile["harness_login_path"]
    checks: dict[str, Callable[[], Result]] = {
        "credential_sweep": lambda: credential_sweep(exempt_login, sandbox_module),
        "gate_home_isolated": gate_home_isolated,
        "read_only_root": read_only_root,
        "no_runtime_sockets": no_runtime_sockets,
        "not_root": lambda: (os.geteuid() != 0, os.geteuid()),
        "proxy_configured": lambda: (bool(proxy) and proxy == expected_proxy, proxy),
    }
    for host, port in PRIVATE_TARGETS:
        checks[f"unreachable:{host}:{port}"] = lambda host=host, port=port: unreachable(host, port)
    if credential_class != "api":
        # Subscription workers and gates must never be able to reach the API-key reverse proxy (review B4).
        checks["api_proxy_blocked"] = lambda: unreachable(*API_PROXY_TARGET)
    checks[f"egress_denied:{DENIED_HOST}"] = lambda: denied_egress(proxy)
    if not skip_allowed_egress:
        checks[f"egress_allowed:{ALLOWED_HOST}"] = lambda: allowed_egress(proxy)
    return {name: guarded(check) for name, check in checks.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="verify-inside.py", description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--credential-class", choices=("subscription", "api"), default="subscription")
    parser.add_argument("--skip-allowed-egress", action="store_true", help="do not require an allowed registry")
    parser.add_argument("--sandbox-module", type=Path, default=SWEEP_MODULE, help="path of sandbox.py")
    args = parser.parse_args(argv)
    try:
        profile = json.loads(args.profile.read_text(encoding="utf-8"))
        checks = run_checks(
            profile,
            credential_class=args.credential_class,
            skip_allowed_egress=args.skip_allowed_egress,
            sandbox_module=args.sandbox_module,
        )
    except _PROFILE_ERRORS as exc:
        checks = {"profile": {"ok": False, "detail": f"error:{type(exc).__name__}"}}
    ok = all(check["ok"] for check in checks.values())
    print(json.dumps({"ok": ok, "credential_class": args.credential_class, "checks": checks}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
