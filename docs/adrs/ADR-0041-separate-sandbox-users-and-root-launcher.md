# ADR-0041 — Separate Sandbox Unix Accounts and Root Launcher
Status: Proposed (2026-12-22). Drafted during R0-012 for owner review.

## Context
In R0-011, development workers and independent gate runs executed under the same Unix user as `presence_core.devctl` (`ADR-0040`), with the Worker VM itself as the only boundary. R0-012 (`ADR-0033` section 3) requires running each worker and gate command in an isolated, non-root gVisor (`runsc`) container with a read-only root filesystem, no Docker socket exposure (`E-038`), and strict separation between controller state, worker execution, gate verification, and outbound proxy credentials.

Giving `presence-devctl` direct membership in the `docker` group is equivalent to host root (`E-038`): any bug or compromise in the controller process would allow mounting `/` or reading `/etc/presence/proxy/keys`.

## Decision
1. **Four dedicated Unix accounts plus one shared group (`infra/devsandbox/install.sh`):**
   - `presence-devctl` (UID `21000`, GID `21000` `presence-dev`): owns `/var/lib/presence-devctl/runs` (`0750`), orchestrates Git worktrees, database state, and invokes only the root launcher. Has no `docker` group membership and cannot read proxy keys or worker credentials.
   - `presence-worker` (UID `21001`, GID `21000` `presence-dev`): non-root UID inside worker and verify containers; owns only its harness login file (`/home/presence-worker/.claude/.credentials.json`, mounted read-only on subscription runs).
   - `presence-gate` (UID `21002`, GID `21000` `presence-dev`): non-root UID inside gate containers; gets a fresh tmpfs `HOME` and only the clean verification worktree (`verify-<uuid>`), never the worker session directory or harness login.
   - `presence-proxy` (UID `21003`, own primary group `presence-proxy`, `/usr/sbin/nologin`, not in `presence-dev`): owns `/etc/presence/proxy/keys` (`0700`) and runs the host egress proxy (`ADR-0044`).
   - Numeric UIDs/GIDs (`21000`–`21002`) match between host (`install.sh`) and container (`infra/devsandbox/Dockerfile`) so bind-mounted worktrees preserve exact ownership without world-writable permissions.
2. **Narrow root launcher (`/usr/local/libexec/presence/run-sandbox`, mode `0755`, owned by `root:root`):**
   - Installed via `infra/devsandbox/install.sh` with a single `sudoers.d` rule granting `presence-devctl` `NOPASSWD: /usr/local/libexec/presence/run-sandbox` with `!setenv, env_reset` and fixed `secure_path`.
   - Runs with `#!/usr/bin/python3 -I` (isolated mode) and fixed `CLIENT_ENV` (`PATH`, `HOME`, `LANG`) so caller environment variables (`DOCKER_HOST`, `PYTHONPATH`) cannot redirect Docker or Python.
   - Validates every caller argument fail-closed: canonical UUID run IDs, `realpath(cwd)` strictly equal to `<work_root>/<uuid>/(workspace|verify|verify-<uuid>)` with symlink rejection, allow-listed executables (`claude`/`prime-agent` for `worker`, `make`/`python3`/`uv`/`pnpm` for `gate`), session-scoped path rewriting for `--settings` and `--session-dir`, and root-owned profile loading from `/etc/presence/devsandbox/dev-worker.v1.json`.
   - Always enforces `--pull=never`, `--runtime=runsc`, `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--network=presence-sandbox`, resource limits (`vcpus`, `memory_mb`, no swap, `pids`), and zero Docker socket mounts.
   - Names and labels each container by run and, when the controller passes `--attempt <uuid>`, by launch attempt, so a controller that lost its lease can stop only its own container. Refuses `--credential-class subscription` for any program but `claude`.

## Alternatives considered
- **Put `presence-devctl` in the `docker` group:** Rejected (`E-038`); grants unrestricted host root equivalence to the controller process.
- **Rootless Docker / Podman inside `presence-devctl`:** Rejected for R0; complicates gVisor (`runsc`) networking and still lets controller code manipulate container flags and mounts arbitrarily.
- **Run gates directly as `presence-gate` without a container:** Rejected; shares host filesystem and network namespace instead of enforcing read-only root, gVisor syscall isolation, and the `presence-sandbox` egress boundary.

## Consequences
- Neither workers nor `presence-devctl` hold Docker socket access.
- Gate verification cannot read the harness login or mutate worker session files, and workers cannot mutate gate `HOME` caches.
- Host setup requires an operator-run `sudo infra/devsandbox/install.sh` step on the Worker VM (never executed by workers).

## Security impact
- Reduces host-escape blast radius from a compromised worker or controller to the narrow allow-listed `run-sandbox` CLI contract.
- Residual risk: `presence-devctl` owns `/var/lib/presence-devctl/runs` and is treated as the trusted controller; a compromised `presence-devctl` could race a directory symlink swap between `run-sandbox`'s `checked_dir` check and `docker run` mount. Workers inside the container cannot perform that swap because only the directory contents are visible inside the mount.

## Cost/operational impact
Zero extra dependencies (stdlib Python + `sudo` + Docker + gVisor). Adds per-run container startup overhead (~1–2 seconds per worker/gate invocation).

## Migration / rollback
Operator runs `infra/devsandbox/install.sh` on the Worker VM. Rollback removes `/etc/sudoers.d/presence-devsandbox` and `/usr/local/libexec/presence/run-sandbox`, and switches `PRESENCE_DEVCTL_SANDBOX_PROFILE` back to a previous versioned profile (or halts autonomous runs until restored).

## Supersedes
None. Refines `ADR-0040` by replacing `none-r0-012` with `dev-worker@1`.

## Superseded by
None.
