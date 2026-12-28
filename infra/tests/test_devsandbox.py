"""Offline tests for the R0-012 development sandbox launcher, egress proxy and host files."""

from __future__ import annotations

import ast
import configparser
import http.client
import importlib.machinery
import importlib.util
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
DEVSANDBOX = ROOT / "infra" / "devsandbox"
PROFILE = DEVSANDBOX / "profiles" / "dev-worker.v1.json"
LAUNCHER = DEVSANDBOX / "run-sandbox"
SAMPLE_RUN_ID = "11111111-2222-4333-8444-555555555555"
SUBSCRIPTION = ("--credential-class", "subscription")


def _load_module(name: str, path: Path) -> Any:
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None  # noqa: S101
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


proxy_mod = _load_module("presence_devsandbox_proxy", DEVSANDBOX / "proxy.py")
verify_mod = _load_module("presence_devsandbox_verify_inside", DEVSANDBOX / "verify-inside.py")
launcher_mod = _load_module("presence_devsandbox_run_sandbox", LAUNCHER)


class RunSandboxTests(unittest.TestCase):
    def _run(
        self, args: list[str], *, cwd: Path, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        run_env = {k: v for k, v in os.environ.items() if k != "PRESENCE_DEVCTL_RUN_ID"}
        if env:
            run_env.update(env)
        return subprocess.run(  # noqa: S603
            [sys.executable, str(LAUNCHER), *args],
            cwd=cwd,
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
        )

    def _make_run_dirs(self, tmp: str, run_id: str = SAMPLE_RUN_ID) -> tuple[Path, Path, Path, Path]:
        work_root = Path(tmp) / "runs"
        base = work_root / run_id
        workspace = base / "workspace"
        session = base / "session"
        verify = base / "verify"
        for d in (workspace, session, verify):
            d.mkdir(parents=True)
        return work_root, workspace, session, verify

    def test_worker_dry_run_enforces_hardening_and_maps_session_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_root, workspace, session, _ = self._make_run_dirs(tmp)
            settings_file = session.parent / "controller-settings.json"
            settings_file.write_text("{}", encoding="utf-8")
            proc = self._run(
                [
                    "worker",
                    *SUBSCRIPTION,
                    "--dry-run",
                    "--profile",
                    str(PROFILE),
                    "--work-root",
                    str(work_root),
                    "--",
                    "claude",
                    "--print",
                    "--settings",
                    str(settings_file),
                ],
                cwd=workspace,
                env={"PRESENCE_DEVCTL_RUN_ID": SAMPLE_RUN_ID, "ANTHROPIC_API_KEY": "sk-ant-should-not-leak"},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            plan = json.loads(proc.stdout)
            argv: list[str] = plan["argv"]
            self.assertEqual(plan["mode"], "worker")
            self.assertEqual(plan["run_id"], SAMPLE_RUN_ID)
            for flag in (
                "--rm",
                "--init",
                "--pull=never",
                "--runtime=runsc",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--network=presence-sandbox",
                "--cpus=4",
                "--memory=8192m",
                "--memory-swap=8192m",
                "--pids-limit=1024",
                "--user=presence-worker",
                "--workdir=/workspace",
                "--interactive",
                f"--name=presence-sandbox-worker-{SAMPLE_RUN_ID}",
                "--label=presence.sandbox.managed=true",
                f"--label=presence.sandbox.run_id={SAMPLE_RUN_ID}",
                "--label=presence.sandbox.role=worker",
            ):
                self.assertIn(flag, argv)
            joined = " ".join(argv)
            self.assertNotIn("docker.sock", joined)
            self.assertNotIn("sk-ant-should-not-leak", joined)
            self.assertIn("--settings", argv)
            self.assertEqual(argv[argv.index("--settings") + 1], "/etc/presence/controller-settings.json")
            self.assertIn(f"--volume={workspace}:/workspace:rw", argv)
            self.assertIn(f"--volume={session}:/session:rw", argv)
            self.assertIn(
                "--tmpfs=/home/presence-worker:rw,nosuid,nodev,uid=21001,gid=21000,mode=0700,size=1g",
                argv,
            )
            self.assertIn(f"--volume={session.parent / 'claude-state'}:/home/presence-worker/.claude:rw", argv)
            self.assertIn(f"--volume={settings_file}:/etc/presence/controller-settings.json:ro", argv)
            self.assertIn(
                "--volume=/home/presence-worker/.claude/.credentials.json:/home/presence-worker/.claude/.credentials.json:ro",
                argv,
            )
            # Subscription runs stay on br-presence and must never be routed to the paid API-key proxy.
            self.assertIn("--network=presence-sandbox", argv)
            self.assertNotIn("ANTHROPIC_BASE_URL", joined)
            self.assertNotIn("GOOGLE_GEMINI_BASE_URL", joined)

    def test_api_worker_enables_api_proxy_and_never_mounts_subscription_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_root, workspace, session, _ = self._make_run_dirs(tmp)
            proc = self._run(
                [
                    "worker",
                    "--dry-run",
                    "--profile",
                    str(PROFILE),
                    "--work-root",
                    str(work_root),
                    "--credential-class",
                    "api",
                    "--",
                    "prime-agent",
                    "--mode",
                    "rpc",
                    f"--session-dir={session}",
                ],
                cwd=workspace,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            argv = json.loads(proc.stdout)["argv"]
            joined = " ".join(argv)
            self.assertIn("--network=presence-sandbox-api", argv)
            self.assertIn("--session-dir=/session", argv)
            self.assertIn("--env=HTTP_PROXY=http://10.88.1.1:3128", argv)
            self.assertIn("--env=NO_PROXY=localhost,127.0.0.1,10.88.1.1", argv)
            self.assertIn("--env=ANTHROPIC_BASE_URL=http://10.88.1.1:3129/anthropic", argv)
            self.assertIn("--env=OPENAI_BASE_URL=http://10.88.1.1:3129/deepseek", argv)
            self.assertIn("--env=GOOGLE_GEMINI_BASE_URL=http://10.88.1.1:3129/google", argv)
            self.assertNotIn(".credentials.json", joined)

    def test_gate_dry_run_strips_env_prefix_and_never_mounts_session_or_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_root, _, _, verify = self._make_run_dirs(tmp)
            proc = self._run(
                [
                    "gate",
                    "--dry-run",
                    "--profile",
                    str(PROFILE),
                    "--work-root",
                    str(work_root),
                    "--",
                    "env",
                    "-i",
                    "PATH=/usr/bin",
                    "HOME=/tmp/host-home",
                    "make",
                    "check",
                ],
                cwd=verify,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            argv = json.loads(proc.stdout)["argv"]
            self.assertIn("--user=presence-gate", argv)
            self.assertIn(
                "--tmpfs=/home/presence-gate:rw,nosuid,nodev,uid=21002,gid=21000,mode=0700,size=2g",
                argv,
            )
            self.assertIn(f"--volume={verify}:/workspace:rw", argv)
            self.assertEqual(argv[-2:], ["make", "check"])
            joined = " ".join(argv)
            self.assertNotIn("/session", joined)
            self.assertNotIn(".credentials.json", joined)
            self.assertNotIn("ANTHROPIC_BASE_URL", joined)
            self.assertNotIn("docker.sock", joined)

    def test_a_gate_runs_in_the_worktree_of_its_own_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_root, workspace, _, _ = self._make_run_dirs(tmp)
            args = ["gate", "--dry-run", "--profile", str(PROFILE), "--work-root", str(work_root), "--", "make"]
            own = workspace.parent / "verify-22222222-3333-4444-8555-666666666666"
            own.mkdir()
            (own / ".git").write_text("gitdir: x")
            proc = self._run(args, cwd=own)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            argv = json.loads(proc.stdout)["argv"]
            volumes = [a for a in argv if a.startswith("--volume=")]
            self.assertEqual(volumes, [f"--volume={own}:/workspace:rw", f"--volume={own}/.git:/workspace/.git:ro"])
            for name in ("verify-", "verify-x", f"verify-{SAMPLE_RUN_ID}-x", f"workspace-{SAMPLE_RUN_ID}", "session"):
                other = workspace.parent / name
                other.mkdir(exist_ok=True)
                with self.subTest(name=name):
                    self.assertEqual(self._run(args, cwd=other).returncode, 2)
            linked = workspace.parent / "verify-33333333-4444-4555-8666-777777777777"
            linked.symlink_to(workspace)
            self.assertEqual(self._run(args, cwd=linked).returncode, 2)
            work = ["worker", *SUBSCRIPTION, *args[1:-1], "claude"]
            self.assertEqual(self._run(work, cwd=own).returncode, 2)  # a worker never starts in one
            (own / "made-by-gate").write_text("x")
            os.chmod(own / "made-by-gate", 0o600)
            launcher_mod.repair_run_permissions(work_root, SAMPLE_RUN_ID)
            self.assertEqual(stat.S_IMODE((own / "made-by-gate").stat().st_mode), 0o660)

    def test_verify_stop_and_list_dry_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_root, workspace, session, _ = self._make_run_dirs(tmp)
            v = self._run(
                [
                    "verify",
                    *SUBSCRIPTION,
                    "--dry-run",
                    "--profile",
                    str(PROFILE),
                    "--work-root",
                    str(work_root),
                    SAMPLE_RUN_ID,
                ],
                cwd=ROOT,
            )
            self.assertEqual(v.returncode, 0, v.stderr)
            v_argv = json.loads(v.stdout)["argv"]
            self.assertIn("--runtime=runsc", v_argv)
            self.assertIn(f"--volume={workspace}:/workspace:ro", v_argv)
            self.assertIn(f"--volume={session}:/session:ro", v_argv)
            self.assertEqual(
                v_argv[-7:],
                [
                    "python3",
                    "-I",
                    "/opt/presence/verify-inside.py",
                    "--profile",
                    "/etc/presence/devsandbox/profile.json",
                    "--credential-class",
                    "subscription",
                ],
            )

            s = self._run(["stop", "--dry-run", SAMPLE_RUN_ID], cwd=ROOT)
            self.assertEqual(s.returncode, 0, s.stderr)
            s_plan = json.loads(s.stdout)
            self.assertIn(f"--filter=label=presence.sandbox.run_id={SAMPLE_RUN_ID}", s_plan["argv"])

            ls = self._run(["list", "--dry-run"], cwd=ROOT)
            self.assertEqual(ls.returncode, 0, ls.stderr)
            ls_argv = json.loads(ls.stdout)["argv"]
            self.assertIn("--all", ls_argv)
            self.assertIn("--filter=label=presence.sandbox.managed=true", ls_argv)
            self.assertNotIn("--quiet", ls_argv)

    def test_negative_security_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_root, workspace, _session, verify = self._make_run_dirs(tmp)
            outside = Path(tmp) / "outside.json"
            outside.write_text("{}", encoding="utf-8")
            link_ws = work_root / "22222222-3333-4444-8555-666666666666" / "workspace"
            link_ws.parent.mkdir(parents=True)
            link_ws.symlink_to(Path(tmp))

            cases = [
                # Non-UUID run ID
                (["verify", *SUBSCRIPTION, "--dry-run", "--profile", str(PROFILE), "not-a-uuid"], ROOT, None),
                # Overrides forbidden without --dry-run
                (["list", "--profile", str(PROFILE)], ROOT, None),
                (["list", "--work-root", str(work_root)], ROOT, None),
                # cwd outside work_root/<uuid>/workspace
                (
                    [
                        "worker",
                        *SUBSCRIPTION,
                        "--dry-run",
                        "--profile",
                        str(PROFILE),
                        "--work-root",
                        str(work_root),
                        "--",
                        "claude",
                    ],
                    verify,
                    None,
                ),
                # Symlink escape cwd
                (
                    [
                        "worker",
                        *SUBSCRIPTION,
                        "--dry-run",
                        "--profile",
                        str(PROFILE),
                        "--work-root",
                        str(work_root),
                        "--",
                        "claude",
                    ],
                    link_ws,
                    None,
                ),
                # Run marker mismatch
                (
                    [
                        "worker",
                        *SUBSCRIPTION,
                        "--dry-run",
                        "--profile",
                        str(PROFILE),
                        "--work-root",
                        str(work_root),
                        "--",
                        "claude",
                    ],
                    workspace,
                    {"PRESENCE_DEVCTL_RUN_ID": "99999999-2222-4333-8444-555555555555"},
                ),
                # Disallowed binaries
                (
                    [
                        "worker",
                        *SUBSCRIPTION,
                        "--dry-run",
                        "--profile",
                        str(PROFILE),
                        "--work-root",
                        str(work_root),
                        "--",
                        "bash",
                        "-c",
                        "id",
                    ],
                    workspace,
                    None,
                ),
                (
                    [
                        "gate",
                        "--dry-run",
                        "--profile",
                        str(PROFILE),
                        "--work-root",
                        str(work_root),
                        "--",
                        "/bin/sh",
                        "-c",
                        "id",
                    ],
                    verify,
                    None,
                ),
                # Unexpected env flag on gate
                (
                    [
                        "gate",
                        "--dry-run",
                        "--profile",
                        str(PROFILE),
                        "--work-root",
                        str(work_root),
                        "--",
                        "env",
                        "-u",
                        "HOME",
                        "make",
                        "check",
                    ],
                    verify,
                    None,
                ),
                # --settings pointing outside session dir
                (
                    [
                        "worker",
                        *SUBSCRIPTION,
                        "--dry-run",
                        "--profile",
                        str(PROFILE),
                        "--work-root",
                        str(work_root),
                        "--",
                        "claude",
                        "--settings",
                        str(outside),
                    ],
                    workspace,
                    None,
                ),
            ]
            for args, cwd, env in cases:
                with self.subTest(args=args):
                    proc = self._run(args, cwd=cwd, env=env)
                    self.assertNotEqual(proc.returncode, 0, f"expected refusal for {args}: {proc.stdout}")

    def test_worker_and_verify_refuse_a_missing_or_unknown_credential_class(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_root, workspace, _, _ = self._make_run_dirs(tmp)
            common = ["--dry-run", "--profile", str(PROFILE), "--work-root", str(work_root)]
            for mode, rest in (("worker", ["--", "claude"]), ("verify", [SAMPLE_RUN_ID])):
                ok = self._run([mode, *SUBSCRIPTION, *common, *rest], cwd=workspace)
                self.assertEqual(ok.returncode, 0, ok.stderr)  # only the option decides the cases below
                for option in ([], ["--credential-class", ""], ["--credential-class", "API"], ["--credential-class"]):
                    with self.subTest(mode=mode, option=option):
                        proc = self._run([mode, *option, *common, *rest], cwd=workspace)
                        self.assertEqual(proc.returncode, 2, proc.stdout)
                        self.assertIn("--credential-class", proc.stderr)
                        self.assertEqual(proc.stdout, "")  # no command line was built, so no login was mounted

    def test_credential_class_is_given_once_and_the_login_goes_to_claude_code_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_root, workspace, _, _ = self._make_run_dirs(tmp)
            common = ["--dry-run", "--profile", str(PROFILE), "--work-root", str(work_root)]
            api = ["--credential-class", "api"]
            for mode, rest in (("worker", ["--", "claude"]), ("verify", [SAMPLE_RUN_ID])):
                for twice in ([*api, *SUBSCRIPTION], [*SUBSCRIPTION, *api], [*api, "--credential-class=api"]):
                    with self.subTest(mode=mode, twice=twice):
                        proc = self._run([mode, *twice, *common, *rest], cwd=workspace)
                        self.assertEqual((proc.returncode, proc.stdout), (2, ""))
                        self.assertIn("more than once", proc.stderr)
            proc = self._run(["worker", *SUBSCRIPTION, *common, "--", "prime-agent"], cwd=workspace)
            self.assertEqual((proc.returncode, proc.stdout), (2, ""))
            self.assertIn("not allowed for prime-agent", proc.stderr)
            for ok in ([*SUBSCRIPTION, *common, "--", "claude"], [*api, *common, "--", "prime-agent"]):
                self.assertEqual(self._run(["worker", *ok], cwd=workspace).returncode, 0)

    def test_containers_belong_to_one_launch_attempt(self) -> None:
        first, second = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002"
        with tempfile.TemporaryDirectory() as tmp:
            work_root, workspace, _, _ = self._make_run_dirs(tmp)
            common = ["--dry-run", "--profile", str(PROFILE), "--work-root", str(work_root)]
            for mode, rest in (("worker", ["--", "claude"]), ("verify", [SAMPLE_RUN_ID])):
                proc = self._run([mode, *SUBSCRIPTION, *common, "--attempt", first, *rest], cwd=workspace)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                argv = json.loads(proc.stdout)["argv"]
                self.assertIn(f"--name=presence-sandbox-{mode}-{SAMPLE_RUN_ID}-aaaaaaaa", argv)
                self.assertIn(f"--label=presence.sandbox.attempt={first}", argv)
                self.assertIn(f"--label=presence.sandbox.run_id={SAMPLE_RUN_ID}", argv)
            for bad in ("x", "", "--force", first.upper()):
                proc = self._run(["stop", "--dry-run", f"--attempt={bad}", SAMPLE_RUN_ID], cwd=ROOT)
                self.assertEqual((proc.returncode, proc.stdout), (2, ""), bad)
            both = self._run(["stop", "--dry-run", "--unlabelled", "--attempt", first, SAMPLE_RUN_ID], cwd=ROOT)
            self.assertEqual((both.returncode, both.stdout), (2, ""))

            # A Docker with one container per attempt plus a legacy unlabelled container:
            # stopping one attempt leaves the other alone, and --unlabelled stops only the legacy one (B1).
            leases = Path(tmp) / "leases"
            leases.mkdir()
            alive = {"c0": "", "c1": first, "c2": second}

            def docker_run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
                if argv[:2] == ["/usr/bin/docker", "rm"]:
                    for container in argv[3:]:
                        del alive[container]
                    return subprocess.CompletedProcess(argv, 0, "", "")
                self.assertIn(f"--filter=label=presence.sandbox.run_id={SAMPLE_RUN_ID}", argv)
                if any(a.startswith("--format=") for a in argv):
                    stdout = "\n".join(f"{c}\t{attempt}" for c, attempt in alive.items()) + ("\n" if alive else "")
                    return subprocess.CompletedProcess(argv, 0, stdout, "")
                wanted = [a.rpartition("=")[2] for a in argv if "presence.sandbox.attempt" in a]
                rows = [c for c, attempt in alive.items() if not wanted or attempt in wanted]
                return subprocess.CompletedProcess(argv, 0, "\n".join(rows) + ("\n" if rows else ""), "")

            for attempt in ("", first, second):
                launcher_mod.allocate_lease(
                    leases,
                    prefix="10.88.1",
                    run_id=SAMPLE_RUN_ID,
                    role="worker",
                    credential_class="api",
                    active_fn=set,
                    trusted=False,
                    attempt=attempt,
                )
            with mock.patch.object(launcher_mod.subprocess, "run", docker_run):
                launcher_mod.stop(SAMPLE_RUN_ID, first, work_root=work_root, leases_dir=leases)
                self.assertEqual(alive, {"c0": "", "c2": second})
                launcher_mod.stop(SAMPLE_RUN_ID, work_root=work_root, leases_dir=leases, unlabelled=True)
                self.assertEqual(alive, {"c2": second})
                (kept,) = leases.glob("*.json")
                lease = json.loads(kept.read_text(encoding="utf-8"))
                self.assertEqual(lease["attempt"], second)
                self.assertEqual(lease["container"], f"presence-sandbox-worker-{SAMPLE_RUN_ID}-bbbbbbbb")
                launcher_mod.stop(SAMPLE_RUN_ID, work_root=work_root, leases_dir=leases)  # explicit cancel: all of it
                self.assertEqual((alive, list(leases.glob("*.json"))), ({}, []))

    def test_lease_allocation_reclaims_stale_and_releases_on_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            leases = Path(tmp)
            # Active container keeps .2; stale lease (>15s, not active) on .3 is reclaimed; fresh lease on .4 is kept.
            (leases / "10.88.1.2.json").write_text(
                json.dumps(
                    {
                        "run_id": "22222222-2222-4222-8222-222222222222",
                        "container": "presence-sandbox-worker-22222222-2222-4222-8222-222222222222",
                        "credential_class": "api",
                        "created_at": 100.0,
                    }
                ),
                encoding="utf-8",
            )
            (leases / "10.88.1.3.json").write_text(
                json.dumps(
                    {
                        "run_id": "33333333-3333-4333-8333-333333333333",
                        "container": "presence-sandbox-worker-33333333-3333-4333-8333-333333333333",
                        "credential_class": "api",
                        "created_at": 100.0,
                    }
                ),
                encoding="utf-8",
            )
            (leases / "10.88.1.4.json").write_text(
                json.dumps(
                    {
                        "run_id": "44444444-4444-4444-8444-444444444444",
                        "container": "presence-sandbox-worker-44444444-4444-4444-8444-444444444444",
                        "credential_class": "api",
                        "created_at": 195.0,
                    }
                ),
                encoding="utf-8",
            )
            ip = launcher_mod.allocate_lease(
                leases,
                prefix="10.88.1",
                run_id=SAMPLE_RUN_ID,
                role="worker",
                credential_class="api",
                active_fn=lambda: {"presence-sandbox-worker-22222222-2222-4222-8222-222222222222"},
                now=300.0,
                trusted=False,
            )
            self.assertEqual(ip, "10.88.1.3")
            self.assertTrue((leases / "10.88.1.2.json").exists())
            self.assertTrue((leases / "10.88.1.4.json").exists())
            written = json.loads((leases / "10.88.1.3.json").read_text(encoding="utf-8"))
            self.assertEqual(written["run_id"], SAMPLE_RUN_ID)
            self.assertEqual(written["credential_class"], "api")

            argv = launcher_mod.with_ip(["/usr/bin/docker", "run", "--network=presence-sandbox-api", "img"], ip)
            self.assertEqual(argv, ["/usr/bin/docker", "run", "--network=presence-sandbox-api", f"--ip={ip}", "img"])

            launcher_mod.release_leases(leases, SAMPLE_RUN_ID)
            self.assertFalse((leases / "10.88.1.3.json").exists())
            self.assertTrue((leases / "10.88.1.2.json").exists())

    def test_prepare_shared_tree_does_not_follow_symlinks_and_repairs_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside-secret"
            outside.write_text("root-only", encoding="utf-8")
            os.chmod(outside, 0o600)

            work_root, workspace, session, _ = self._make_run_dirs(tmp)
            nested = workspace / "sub"
            nested.mkdir()
            worker_file = nested / "artifact.txt"
            worker_file.write_text("hello", encoding="utf-8")
            os.chmod(worker_file, 0o600)
            os.chmod(nested, 0o700)
            os.symlink(outside, workspace / "escape-link")
            os.symlink(base, workspace / "dir-link")
            session_file = session / "transcript.txt"
            session_file.write_text("hi", encoding="utf-8")
            os.chmod(session_file, 0o600)

            launcher_mod.repair_run_permissions(work_root, SAMPLE_RUN_ID)

            # Outside symlink target must remain 0600 (never chmod'd through symlink, review N1).
            self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o600)
            # Real worker-created dirs and files become group-writable for presence-devctl cleanup (review B2/M6).
            self.assertEqual(stat.S_IMODE(nested.stat().st_mode) & 0o0770, 0o0770)
            self.assertEqual(stat.S_IMODE(worker_file.stat().st_mode) & 0o0660, 0o0660)
            self.assertEqual(stat.S_IMODE(session_file.stat().st_mode) & 0o0660, 0o0660)


def _recv_all(sock: socket.socket) -> bytes:
    chunks: list[bytes] = []
    while chunk := sock.recv(4096):
        chunks.append(chunk)
    return b"".join(chunks)


class _FakeTlsContext:
    """Pass-through TLS stub for offline loopback tests (verifies server_hostname was passed)."""

    def __init__(self) -> None:
        self.hostnames: list[str] = []

    def wrap_socket(self, sock: socket.socket, *, server_hostname: str) -> socket.socket:
        self.hostnames.append(server_hostname)
        return sock


class EgressProxyTests(unittest.TestCase):
    def _start_echo_server(self) -> tuple[socket.socket, int]:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)

        def accept_loop() -> None:
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    data = conn.recv(4096)
                    if data:
                        conn.sendall(b"ECHO:" + data)

        threading.Thread(target=accept_loop, daemon=True).start()
        return srv, srv.getsockname()[1]

    def _start_http_capture_server(self) -> tuple[socket.socket, int, list[dict[str, Any]]]:
        captured: list[dict[str, Any]] = []
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(10)

        def serve() -> None:
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    raw = b""
                    while b"\r\n\r\n" not in raw:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        raw += chunk
                    head, _, rest = raw.partition(b"\r\n\r\n")
                    lines = head.decode("latin1").split("\r\n")
                    req_line = lines[0]
                    headers: dict[str, str] = {}
                    for line in lines[1:]:
                        k, _, v = line.partition(":")
                        headers[k.lower().strip()] = v.strip()
                    length = int(headers.get("content-length", "0"))
                    while len(rest) < length:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        rest += chunk
                    captured.append({"request_line": req_line, "headers": headers, "body": rest.decode("utf-8")})
                    body = b'{"ok":true}\n'
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                        + body
                    )

        threading.Thread(target=serve, daemon=True).start()
        return srv, srv.getsockname()[1], captured

    def test_connect_proxy_allow_and_deny_rules(self) -> None:
        allow_hosts, deny_cidrs = proxy_mod.load_network(PROFILE)
        echo_srv, echo_port = self._start_echo_server()
        self.addCleanup(echo_srv.close)

        dns_table: dict[str, list[str]] = {
            "pypi.org": ["93.184.216.34"],
            "api.osv.dev": ["93.184.216.34", "169.254.169.254"],  # mixed public + metadata -> deny
            "deb.debian.org": ["64:ff9b::10.0.0.1"],  # NAT64 private IPv4 -> deny
            "security.debian.org": ["::ffff:127.0.0.1"],  # IPv4-mapped loopback -> deny
        }
        connected_ips: list[str] = []
        logs: list[dict[str, Any]] = []

        def fake_connector(addr: Any, port: int, timeout: float) -> socket.socket:
            connected_ips.append(str(addr))
            return socket.create_connection(("127.0.0.1", echo_port), timeout=timeout)

        server = proxy_mod.EgressConnectServer(
            bind=("127.0.0.1", 0),
            allow_hosts=allow_hosts,
            deny_cidrs=deny_cidrs,
            resolver=lambda host, _port: dns_table.get(host, []),
            connector=fake_connector,
            idle_seconds=5.0,
            log=logs.append,
        )
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        # Allowed host succeeds and relays bytes.
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.sendall(b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org:443\r\n\r\n")
            resp = sock.recv(1024)
            self.assertTrue(resp.startswith(b"HTTP/1.1 200 "), resp)
            sock.sendall(b"hello-tunnel")
            self.assertEqual(sock.recv(1024), b"ECHO:hello-tunnel")
        self.assertEqual(connected_ips, ["93.184.216.34"])

        # Denied requests never invoke fake_connector.
        denied_requests = [
            (b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n", b"403", "not_allow_listed"),
            (b"CONNECT pypi.org:80 HTTP/1.1\r\nHost: pypi.org:80\r\n\r\n", b"403", "port"),
            (b"CONNECT 93.184.216.34:443 HTTP/1.1\r\nHost: 93.184.216.34:443\r\n\r\n", b"403", "ip_literal"),
            (b"CONNECT 2130706433:443 HTTP/1.1\r\nHost: 2130706433:443\r\n\r\n", b"403", "ip_literal"),
            (b"CONNECT api.osv.dev:443 HTTP/1.1\r\nHost: api.osv.dev:443\r\n\r\n", b"403", "blocked_address"),
            (b"CONNECT deb.debian.org:443 HTTP/1.1\r\nHost: deb.debian.org:443\r\n\r\n", b"403", "blocked_address"),
            (
                b"CONNECT security.debian.org:443 HTTP/1.1\r\nHost: security.debian.org:443\r\n\r\n",
                b"403",
                "blocked_address",
            ),
            (b"GET http://pypi.org/ HTTP/1.1\r\nHost: pypi.org\r\n\r\n", b"405", "method"),
        ]
        for raw, expected_code, expected_reason in denied_requests:
            with self.subTest(reason=expected_reason):
                with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
                    sock.sendall(raw)
                    sock.shutdown(socket.SHUT_WR)
                    reply = _recv_all(sock)
                self.assertIn(b"HTTP/1.1 " + expected_code, reply)
                self.assertIn(expected_reason.encode("ascii"), reply)
        self.assertEqual(len(connected_ips), 1)  # no denied target ever reached connector

    def test_api_reverse_proxy_injects_keys_strips_client_creds_and_fails_closed(self) -> None:
        allow_hosts, deny_cidrs = proxy_mod.load_network(PROFILE)
        upstream_srv, upstream_port, captured = self._start_http_capture_server()
        self.addCleanup(upstream_srv.close)

        with tempfile.TemporaryDirectory() as tmp:
            keys_dir = Path(tmp)
            (keys_dir / "anthropic").write_text("sk-ant-proxy-secret-value\n", encoding="ascii")
            (keys_dir / "deepseek").write_text("sk-deepseek-proxy-secret\n", encoding="ascii")
            (keys_dir / "google").write_text("AIza-google-proxy-secret\n", encoding="ascii")

            fake_tls = _FakeTlsContext()
            logs: list[dict[str, Any]] = []
            server = proxy_mod.ApiReverseProxyServer(
                bind=("127.0.0.1", 0),
                allow_hosts=allow_hosts,
                deny_cidrs=deny_cidrs,
                keys_dir=keys_dir,
                resolver=lambda _host, _port: [ipaddress.ip_address("93.184.216.34")],
                connector=lambda _addr, _port, timeout: socket.create_connection(
                    ("127.0.0.1", upstream_port), timeout=timeout
                ),
                tls=fake_tls,  # type: ignore[arg-type]
                idle_seconds=5.0,
                log=logs.append,
            )
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            port = server.server_address[1]

            def call(
                method: str, path: str, body: str = "", headers: dict[str, str] | None = None
            ) -> tuple[int, bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                try:
                    conn.request(method, path, body=body.encode("utf-8") if body else None, headers=headers or {})
                    resp = conn.getresponse()
                    return resp.status, resp.read()
                finally:
                    conn.close()

            # Anthropic key injection + client credential stripping.
            status, _ = call(
                "POST",
                "/anthropic/v1/messages",
                body='{"hi":1}',
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": "client-forged",
                    "Authorization": "Bearer forged",
                    "Cookie": "sid=bad",
                },
            )
            self.assertEqual(status, 200)
            req = captured[-1]
            self.assertEqual(req["request_line"], "POST /v1/messages HTTP/1.1")
            self.assertEqual(req["headers"]["host"], "api.anthropic.com")
            self.assertEqual(req["headers"]["x-api-key"], "sk-ant-proxy-secret-value")
            self.assertNotIn("authorization", req["headers"])
            self.assertNotIn("cookie", req["headers"])

            # DeepSeek Bearer injection.
            status, _ = call("POST", "/deepseek/v1/chat/completions", body="{}")
            self.assertEqual(status, 200)
            self.assertEqual(captured[-1]["headers"]["authorization"], "Bearer sk-deepseek-proxy-secret")

            # Google key injection + query-string credential stripping.
            status, _ = call("POST", "/google/v1beta/models?key=client-leak&alt=json", body="{}")
            self.assertEqual(status, 200)
            self.assertEqual(captured[-1]["request_line"], "POST /v1beta/models?alt=json HTTP/1.1")
            self.assertEqual(captured[-1]["headers"]["x-goog-api-key"], "AIza-google-proxy-secret")

            # TLS server_hostname checked for all three upstreams.
            self.assertEqual(
                fake_tls.hostnames, ["api.anthropic.com", "api.deepseek.com", "generativelanguage.googleapis.com"]
            )

            # Unknown prefix refused.
            status, body = call("POST", "/openai/v1/responses", body="{}")
            self.assertEqual(status, 403)
            self.assertIn(b"unknown_prefix", body)

            # Missing key fails closed with 503.
            (keys_dir / "anthropic").unlink()
            status, body = call("POST", "/anthropic/v1/messages", body="{}")
            self.assertEqual(status, 503)
            self.assertIn(b"key_unavailable", body)

            # Request smuggling (CL + TE) refused with 400.
            with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
                sock.sendall(
                    b"POST /deepseek/v1/chat HTTP/1.1\r\nHost: 10.88.0.1:3129\r\n"
                    b"Content-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
                )
                sock.shutdown(socket.SHUT_WR)
                reply = _recv_all(sock)
            self.assertIn(b"400", reply)
            self.assertIn(b"malformed_framing", reply)

            # No secret value ever appears in proxy logs.
            serialized_logs = json.dumps(logs)
            for secret in ("sk-ant-proxy-secret-value", "sk-deepseek-proxy-secret", "AIza-google-proxy-secret"):
                self.assertNotIn(secret, serialized_logs)

    def test_api_proxy_lease_authorization_run_id_logging_and_request_cap(self) -> None:
        allow_hosts, deny_cidrs = proxy_mod.load_network(PROFILE)
        upstream_srv, upstream_port, _ = self._start_http_capture_server()
        self.addCleanup(upstream_srv.close)

        with tempfile.TemporaryDirectory() as tmp:
            keys_dir = Path(tmp) / "keys"
            leases_dir = Path(tmp) / "leases"
            keys_dir.mkdir()
            leases_dir.mkdir()
            (keys_dir / "anthropic").write_text("sk-ant-cap-secret\n", encoding="ascii")

            logs: list[dict[str, Any]] = []
            server = proxy_mod.ApiReverseProxyServer(
                bind=("127.0.0.1", 0),
                allow_hosts=allow_hosts,
                deny_cidrs=deny_cidrs,
                keys_dir=keys_dir,
                leases_dir=leases_dir,
                resolver=lambda _host, _port: [ipaddress.ip_address("93.184.216.34")],
                connector=lambda _addr, _port, timeout: socket.create_connection(
                    ("127.0.0.1", upstream_port), timeout=timeout
                ),
                tls=_FakeTlsContext(),  # type: ignore[arg-type]
                idle_seconds=5.0,
                log=logs.append,
            )
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            port = server.server_address[1]

            def post() -> tuple[int, bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
                try:
                    conn.request("POST", "/anthropic/v1/messages", body=b"{}")
                    resp = conn.getresponse()
                    return resp.status, resp.read()
                finally:
                    conn.close()

            status, body = post()
            self.assertEqual(status, 403)
            self.assertIn(b"api_not_authorized", body)

            lease_file = leases_dir / "127.0.0.1.json"
            lease_file.write_text(
                json.dumps({"run_id": SAMPLE_RUN_ID, "credential_class": "subscription"}), encoding="utf-8"
            )
            self.assertEqual(post()[0], 403)

            lease_file.write_text(
                json.dumps({"run_id": SAMPLE_RUN_ID, "credential_class": "api", "max_api_requests": 1}),
                encoding="utf-8",
            )
            self.assertEqual(post()[0], 200)
            status, body = post()
            self.assertEqual(status, 429)
            self.assertIn(b"proxy_request_limit", body)
            self.assertTrue(any(entry.get("run_id") == SAMPLE_RUN_ID for entry in logs))

    def test_api_proxy_persists_request_cap_across_restarts(self) -> None:
        upstream_srv, upstream_port, _ = self._start_http_capture_server()
        self.addCleanup(upstream_srv.close)

        def fake_resolver(_host: str, _port: int) -> list[Any]:
            return [ipaddress.ip_address("93.184.216.34")]

        def fake_connector(_addr: Any, _port: int, timeout: float) -> socket.socket:
            return socket.create_connection(("127.0.0.1", upstream_port), timeout=timeout)

        with tempfile.TemporaryDirectory() as tmp:
            keys_dir = Path(tmp) / "keys"
            leases_dir = Path(tmp) / "leases"
            state_dir = Path(tmp) / "state"
            for d in (keys_dir, leases_dir, state_dir):
                d.mkdir()
            (keys_dir / "anthropic").write_text("sk-ant-persist-test\n", encoding="utf-8")
            (leases_dir / "127.0.0.1.json").write_text(
                json.dumps({"run_id": SAMPLE_RUN_ID, "credential_class": "api", "max_api_requests": 1}),
                encoding="utf-8",
            )

            def run_once() -> tuple[int, bytes]:
                proxy = proxy_mod.ApiReverseProxyServer(
                    bind=("127.0.0.1", 0),
                    allow_hosts=("api.anthropic.com",),
                    deny_cidrs=("10.0.0.0/8",),
                    keys_dir=keys_dir,
                    resolver=fake_resolver,
                    connector=fake_connector,
                    tls=_FakeTlsContext(),
                    log=lambda _e: None,
                    leases_dir=leases_dir,
                    state_dir=state_dir,
                )
                thread = threading.Thread(target=proxy.serve_forever, daemon=True)
                thread.start()
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", proxy.server_address[1], timeout=5.0)
                    try:
                        conn.request("POST", "/anthropic/v1/messages", body=b"{}")
                        resp = conn.getresponse()
                        return resp.status, resp.read()
                    finally:
                        conn.close()
                finally:
                    proxy.shutdown()
                    proxy.server_close()

            self.assertEqual(run_once()[0], 200)
            # Restarting the proxy with the same state_dir preserves the per-run request count.
            status, body = run_once()
            self.assertEqual(status, 429)
            self.assertIn(b"proxy_request_limit", body)


class VerifyInsideTests(unittest.TestCase):
    def test_mountinfo_read_only_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ro_file = Path(tmp) / "mountinfo_ro"
            ro_file.write_text("27 1 0:24 / / ro,relatime - overlay overlay rw\n", encoding="utf-8")
            self.assertTrue(verify_mod.root_mounted_read_only(ro_file))
            rw_file = Path(tmp) / "mountinfo_rw"
            rw_file.write_text("27 1 0:24 / / rw,relatime - overlay overlay rw\n", encoding="utf-8")
            self.assertFalse(verify_mod.root_mounted_read_only(rw_file))

    def test_no_runtime_sockets_detects_listening_unix_socket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "fake-docker.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(1)
            self.addCleanup(srv.close)
            ok, reachable = verify_mod.no_runtime_sockets((str(sock_path), str(Path(tmp) / "missing.sock")))
            self.assertFalse(ok)
            self.assertEqual(reachable, [str(sock_path)])


class HostArtifactsTests(unittest.TestCase):
    def test_nftables_isolates_sandbox_bridge(self) -> None:
        nft = (DEVSANDBOX / "sandbox.nft").read_text(encoding="utf-8")
        self.assertIn("table inet presence_sandbox", nft)
        self.assertIn('iifname { "br-presence", "br-presence-api" } meta nfproto ipv6 jump deny_input', nft)
        self.assertIn('ip saddr 10.88.0.0/24 iifname "br-presence" ip daddr 10.88.0.1 tcp dport 3128 accept', nft)
        self.assertIn(
            'ip saddr 10.88.1.0/24 iifname "br-presence-api" ip daddr 10.88.1.1 tcp dport { 3128, 3129 } accept', nft
        )
        self.assertIn("ip saddr { 10.88.0.0/24, 10.88.1.0/24 } jump deny_input", nft)
        self.assertIn("ip saddr { 10.88.0.0/24, 10.88.1.0/24 } jump deny_forward", nft)

    def test_systemd_unit_hardening_matches_profile_and_install(self) -> None:
        unit = configparser.ConfigParser(interpolation=None)
        unit.optionxform = str  # type: ignore[assignment]
        unit.read(DEVSANDBOX / "presence-devsandbox-proxy.service", encoding="utf-8")
        svc = unit["Service"]
        self.assertEqual(svc["User"], "presence-proxy")
        self.assertEqual(svc["Group"], "presence-proxy")
        self.assertIn("/usr/sbin/nft -f /etc/nftables.d/presence-sandbox.nft", svc["ExecStartPre"])
        self.assertIn("/usr/bin/python3 -I ", svc["ExecStart"])
        self.assertEqual(svc["NoNewPrivileges"], "yes")
        self.assertEqual(svc["ProtectSystem"], "strict")
        self.assertEqual(svc["ProtectHome"], "yes")
        self.assertEqual(svc["CapabilityBoundingSet"], "")
        self.assertIn("/etc/presence/devsandbox/dev-worker.v1.json", svc["ExecStart"])
        self.assertIn("/etc/presence/proxy/keys", svc["ExecStart"])
        self.assertEqual(svc["StateDirectory"], "presence-proxy")
        self.assertEqual(svc["StateDirectoryMode"], "0700")
        self.assertIn("--state-dir /var/lib/presence-proxy", svc["ExecStart"])
        self.assertIn("10.88.1.1:3129", svc["ExecStart"])

    def test_dockerfile_is_pinned_non_root_and_copies_sweep(self) -> None:
        df = (DEVSANDBOX / "Dockerfile").read_text(encoding="utf-8")
        froms = re.findall(r"(?im)^FROM\s+(\S+)", df)
        self.assertTrue(froms)
        for img in froms:
            self.assertRegex(img, r"@sha256:[0-9a-f]{64}$")
        self.assertIn("sha256sum --check --strict", df)
        self.assertIn("COPY --chmod=0444 apps/core/presence_core/devctl/sandbox.py /opt/presence/sandbox.py", df)
        self.assertIn("COPY --chmod=0444 infra/devsandbox/verify-inside.py /opt/presence/verify-inside.py", df)
        self.assertIn("USER presence-worker", df)
        self.assertNotIn("docker.sock", df)

    def test_shell_scripts_syntax_and_security_invariants(self) -> None:
        for name in ("run-sandbox", "proxy.py"):
            exe = DEVSANDBOX / name
            self.assertEqual(stat.S_IMODE(exe.stat().st_mode) & 0o111, 0o111, f"{name} not executable")
            self.assertTrue(exe.read_text(encoding="utf-8").startswith("#!/usr/bin/python3 -I\n"), name)

        for name in ("install.sh", "revoke-login.sh"):
            script = DEVSANDBOX / name
            self.assertEqual(stat.S_IMODE(script.stat().st_mode) & 0o111, 0o111, f"{name} not executable")
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)  # noqa: S603,S607
            self.assertEqual(res.returncode, 0, res.stderr)

        install = (DEVSANDBOX / "install.sh").read_text(encoding="utf-8")
        for needle in (
            "runsc",
            "presence-dev",
            "presence-devctl",
            "presence-worker",
            "presence-gate",
            "presence-proxy",
            "--internal",
            "enable_icc=false",
            "visudo -cf",
            "!setenv",
            "/usr/local/libexec/presence/run-sandbox",
        ):
            self.assertIn(needle, install)

        revoke = (DEVSANDBOX / "revoke-login.sh").read_text(encoding="utf-8")
        self.assertIn("runuser -u presence-worker", revoke)
        self.assertIn("/home/presence-worker/.claude/.credentials.json", revoke)
        self.assertIn("run-sandbox verify --credential-class subscription <uuid>", revoke)

    def test_standalone_scripts_parse_on_python_3_12(self) -> None:
        scripts = (
            ROOT / "tools" / "supply_chain_check.py",
            ROOT / "tools" / "ci_run.py",
            DEVSANDBOX / "run-sandbox",
            DEVSANDBOX / "proxy.py",
            DEVSANDBOX / "verify-inside.py",
            ROOT / "apps" / "core" / "presence_core" / "devctl" / "sandbox.py",
        )
        for path in scripts:
            with self.subTest(script=path.name):
                ast.parse(path.read_text(encoding="utf-8"), filename=str(path), feature_version=(3, 12))


if __name__ == "__main__":
    unittest.main()
