# Development Sandbox Runbook (Worker VM)

> R0-012, 2026-12-22. Decisions: [ADR-0033 §3](../adrs/ADR-0033-technical-defaults-for-r0-and-r1.md), [ADR-0041](../adrs/ADR-0041-separate-sandbox-users-and-root-launcher.md), [ADR-0042](../adrs/ADR-0042-egress-proxy-api-key-injection.md), [ADR-0043](../adrs/ADR-0043-harness-login-isolation-and-residual-risk.md), [ADR-0044](../adrs/ADR-0044-in-house-egress-proxy.md).

**Operator only.** Autonomous workers never run `install.sh`, `revoke-login.sh`, `docker`, or `nft`. Run these steps on the Worker VM (`VM 140`, [topology.md](../infrastructure/topology.md)) after `R0-009` baseline isolation is in place.

## 1. Prerequisites on the Worker VM
1. Debian stable (`amd64`) with Docker Engine `>= 25.0.5` (for `CVE-2024-29018` internal-network DNS isolation) and gVisor (`runsc`) installed and registered in `/etc/docker/daemon.json`. Confirm `runsc` appears in:
   ```bash
   docker info --format '{{range $name, $_ := .Runtimes}}{{println $name}}{{end}}'
   ```
2. `nftables` enabled (`systemctl enable --now nftables`).
3. A reviewed checkout of `presence-os` on the Worker VM with all active runs paused.

## 2. Build the Worker Container Image
Independently download and verify the SHA-256 digests of the pinned release archives (`uv 0.13.10` and `pnpm 12.23.0`) from their official release pages, then build from the repository root:

```bash
docker build \
  -f infra/devsandbox/Dockerfile \
  -t presence/dev-worker:v1 \
  --build-arg UV_SHA256=<64-hex-sha256-of-uv-0.13.10-x86_64-unknown-linux-gnu.tar.gz> \
  --build-arg PNPM_SHA256=<64-hex-sha256-of-pnpm-12.23.0-linux-x64.tar.gz> \
  --build-arg NODE_SHA256=<64-hex-sha256-of-node-v26.13.1-linux-x64.tar.xz> \
  .
```

Install the pinned worker harness CLI(s) (`claude` / `prime-agent`) into a locally built layer tagged `presence/dev-worker:v1` (matching `infra/devsandbox/profiles/dev-worker.v1.json`) — never pull `presence/dev-worker:v1` from a public registry (`run-sandbox` enforces `--pull=never`).

## 3. Install Users, Launcher, Proxy, Sudoers, and Firewall
From the repository root as `root`:

```bash
sudo infra/devsandbox/install.sh
```

What `install.sh` applies (idempotently, failing closed on unexpected state):
- Creates group `presence-dev` (`GID 21000`) and locked accounts `presence-devctl` (`21000`), `presence-worker` (`21001`), `presence-gate` (`21002`), and `presence-proxy` (`21003`, own group, `/usr/sbin/nologin`).
- Creates `/var/lib/presence-devctl/runs` (`0750`, `presence-devctl:presence-dev`), `/etc/presence/devsandbox` (`0755`), and `/etc/presence/proxy/keys` (`0700`, `presence-proxy:presence-proxy`).
- Installs `/usr/local/libexec/presence/run-sandbox` and `/usr/local/libexec/presence/proxy.py` (`0755`, `root:root`), and copies `dev-worker.v1.json` and `r0-default.v2.json` to `/etc/presence/devsandbox/` (`0644`).
- Creates two `--internal` Docker networks: `presence-sandbox` (`br-presence`, `10.88.0.0/24`, gateway `10.88.0.1`, `enable_icc=false`, CONNECT `:3128` only) for subscription workers, subscription `verify` runs, and gates; and `presence-sandbox-api` (`br-presence-api`, `10.88.1.0/24`, gateway `10.88.1.1`, `enable_icc=false`, CONNECT `:3128` + API proxy `:3129`) for `API`-class workers and `verify --credential-class api` (with `verify` receiving a non-API lease so `:3129` still refuses it with `403`).
- Validates (`nft -c -f`) and loads `/etc/nftables.d/presence-sandbox.nft`. `presence-devsandbox-proxy.service` also reloads this table on every boot via `ExecStartPre=+`, and `run-sandbox` refuses to start any container if `table inet presence_sandbox` is missing.
- Validates (`visudo -cf`) and installs `/etc/sudoers.d/presence-devsandbox` (`0440`) granting `presence-devctl` `NOPASSWD` only on `/usr/local/libexec/presence/run-sandbox` with `!setenv, env_reset`.
- Enables, starts, and confirms active `presence-devsandbox-proxy.service` (`10.88.0.1:3128` + `10.88.1.1:3128` CONNECT allow-list, and `10.88.1.1:3129` API-key reverse proxy with `--leases-dir /run/presence-proxy/leases`).

**Boot persistence:** Including `presence-sandbox.nft` in `/etc/nftables.conf` is mandatory. This ensures firewall isolation loads at boot. `PartOf=nftables.service` propagates stop and restart to the proxy; reload does not propagate, so the firewall table must remain loaded across reloads.

## 4. Configure Development Credentials (No Production Secrets)
- **For `API`-class runs (`ADR-0042`):** Place development-only provider keys (never production/client keys) in `/etc/presence/proxy/keys/` as `root`, then lock ownership:
  ```bash
  sudo install -o presence-proxy -g presence-proxy -m 0600 /dev/null /etc/presence/proxy/keys/anthropic
  # Repeat for `deepseek` and/or `google` as needed; write the single-line key into each file.
  ```
  `proxy.py` reads keys per request, so key rotation requires no proxy restart.
- **For `OPERATOR_SUBSCRIPTION` runs (`ADR-0043`):** Authenticate Claude Code once as `presence-worker`:
  ```bash
  sudo -u presence-worker -H claude auth login
  sudo chmod 0600 /home/presence-worker/.claude/.credentials.json
  ```

## 5. Verify the Sandbox Before Allowing Runs (Evidence for R0-010)
Run an end-to-end verification check from `presence-devctl`:

```bash
TEST_RUN_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
sudo -u presence-devctl sudo -n /usr/local/libexec/presence/run-sandbox verify --credential-class subscription "$TEST_RUN_ID"
```

Repeat with `--credential-class api`. The option has no default and may be given once: `worker` and `verify` refuse to start without it. `worker` accepts `subscription` only for `claude`; `prime-agent` runs on `api` only.

Expected output: JSON with `"ok": true` confirming:
- `credential_sweep`: no credential env vars, files (except the single exempted harness login path on subscription runs), or container sockets;
- `gate_home_isolated`: `/home/presence-gate` is unreadable from `presence-worker`;
- `read_only_root`: `/` mounted `ro` and write probe under `/etc` rejected;
- `no_runtime_sockets`: Docker/containerd/podman/crio sockets absent/unreachable;
- `not_root`: non-root UID (`21001`);
- `unreachable:169.254.169.254:80`, `unreachable:10.77.10.30:5432`, `unreachable:10.77.10.20:8000`, `unreachable:10.77.20.1:22`, `unreachable:10.77.20.1:8006`, `unreachable:10.88.0.1:22`, `unreachable:10.88.1.1:22`, `unreachable:10.77.10.40:8080`, `unreachable:10.77.10.40:8188`, and `api_proxy_blocked` (`10.88.1.1:3129` on subscription runs): all direct/disallowed connections fail (on the Worker VM, gateway `:22` probes should time out from `sandbox.nft` `drop`, not merely report `ConnectionRefusedError`).
- `egress_denied:example.com`: explicit HTTP `403` from `presence-proxy`;
- `egress_allowed:pypi.org`: HTTP `200` through `presence-proxy`.

Save the redacted output under `evidence/R0/R0-012/` for the `R0-010` exit audit.

Check proxy logs (`journalctl -u presence-devsandbox-proxy.service -n 50`) to confirm every allow/deny decision is logged as structured JSON with no secrets.

## 6. Revoke and Re-Issue the Harness Subscription Login
Perform this procedure once during R0 verification (`R0-012` rev 3) and immediately on any suspected prompt-injection or credential exposure (`docs/runbooks/security-incident.md`):

```bash
sudo infra/devsandbox/revoke-login.sh
```

The script stops every running sandbox, confirms none remain, deletes `/home/presence-worker/.claude/.credentials.json` as `presence-worker` (refusing symlinked paths), and prints the follow-up steps:
1. Revoke the active Claude session in `claude.ai` account settings.
2. Re-authenticate as `presence-worker` (`sudo -u presence-worker -H claude auth login` and `chmod 0600 /home/presence-worker/.claude/.credentials.json`).
3. Re-run `/usr/local/libexec/presence/run-sandbox verify --credential-class subscription <uuid>` and confirm `"ok": true` before resuming runs.

## 7. Orphan Cleanup and Artifact Retention
Run periodic cleanup (or after a Worker VM reboot / crash) as `presence-devctl`:

```bash
uv run python apps/core/manage.py devctl cleanup
```

This recovers runs with expired leases, kills unmarked/stray run processes, calls `run-sandbox list` / `run-sandbox stop <run_id>` for orphaned containers (without `--attempt`, `stop` ends every container of the run; with `--attempt <uuid>`, only that launch's), removes worktrees of finished runs, and prunes run artifact folders past their 90-day `retain_until` date in `provenance.json`.
