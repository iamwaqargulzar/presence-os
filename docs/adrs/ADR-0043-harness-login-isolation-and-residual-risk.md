# ADR-0043 — Harness Subscription Login Isolation and Residual Risk
Status: Proposed (2026-12-22). Drafted during R0-012 for owner review.

## Context
Under `ADR-0030` and `R0-012` revision 3, the operator's Claude subscription login is permitted as a **development credential confined to the Worker VM**, strictly for operator-started or explicitly approved runs through the official Claude Code harness. Unlike `API`-class keys (which `ADR-0042` keeps completely outside the container via proxy injection), Claude Code's subscription session requires reading its own OAuth credentials file (`/home/presence-worker/.claude/.credentials.json`).

Prompt injection or malicious code in the workspace could attempt to read, print, or exfiltrate that login file (`E-087`).

## Decision
1. **Single-path read-only confinement:**
   - The subscription login lives outside every repository and worktree at `/home/presence-worker/.claude/.credentials.json` (`0600`, owned by `presence-worker:presence-dev`).
   - `run-sandbox worker --credential-class subscription` bind-mounts that single regular file read-only (`:ro`) after rejecting symlinks.
   - `run-sandbox worker --credential-class api` and `run-sandbox gate` **never** mount the login file.
   - `devctl/sandbox.py` (`credential_sweep`) exempts **only** `os.path.realpath(profile["harness_login_path"])` and fails the run on any other credential file, secret env var, or container socket.
2. **Layered technical controls against accidental or injected disclosure:**
   - **Harness file-tool denial:** `ClaudeCodeWorkerAdapter.settings_file()` writes `permissions.deny` rules blocking `Read(//home/presence-worker/.claude/.credentials.json)` and `Edit(...)` in the controller-owned `--settings` file (`--setting-sources=`, hooks and project MCP servers disabled).
   - **Egress allow-list + nftables (`ADR-0044`):** `br-presence` is `--internal` with `enable_icc=false`, `sandbox.nft` blocks all direct outbound/LAN traffic, and `proxy.py` allows `CONNECT :443` only to exact allow-listed registries and provider endpoints.
   - **Redaction scrubbing (`E-036`, `E-087`):** Both adapter event logs and harness-written files in `session/` are scrubbed via `devctl/sandbox.py:scrub_artifacts()` using `observability.redact()` before retention or provenance recording.
   - **Operator approval gate (`E-061`):** Subscription runs never launch without a live, run-and-profile-bound `RunApproval` written by the owner at a terminal.
   - **Fast revocation and re-issue (`infra/devsandbox/revoke-login.sh`):** Documented and scripted procedure stops all live sandboxes, deletes the credentials file as `presence-worker` (avoiding root symlink traversal), and guides session revocation at `claude.ai` + clean re-login + `run-sandbox verify`.
3. **Explicitly recorded residual risk (requires owner decision on `R0-012` rev 3):**
   - Claude Code's `permissions.deny` rules apply to its built-in file tools (`Read`/`Edit`), **not** to arbitrary commands executed in a shell tool (`Bash`) or test subprocesses running as UID `21001` (`presence-worker`). Because the harness process itself must read `/home/presence-worker/.claude/.credentials.json`, a compromised shell command running as the same UID can still read the file's bytes in memory.
   - In addition, `CONNECT :443` tunnels are end-to-end encrypted and opaque to `proxy.py`, so while arbitrary internet hosts are blocked, an allow-listed host (for example `registry.npmjs.org` or an allow-listed model API endpoint) cannot be content-inspected by the proxy.
   - Because `R0-012` rev 3 requires proving a worker task cannot read the login through its allowed tools and paths, this ADR stays **Proposed**: the owner must either accept this documented residual risk (under the compensating controls: file-tool denial, no production secrets on the Worker VM, operator approval gate, artifact redaction, and `revoke-login.sh`) or prohibit shell tools / subscription logins on autonomous runs.

## Alternatives considered
- **Run the harness under a separate UID from its shell/tool subprocesses:** Rejected for R0; Claude Code spawns its tool subprocesses directly inside its own process tree without a built-in privilege drop boundary.
- **Ban subscription logins on the Worker VM completely and use API keys only:** Rejected by `ADR-0030` (owner already pays for the subscription and authorizes its use for interactive/approved development runs).
- **Proxy OAuth token refresh outside the container:** Rejected; violates `AGENTS.md` / `R0-011` rule against imitating or handling third-party subscription OAuth flows outside the official harness.

## Consequences
- The credential sweep and `Read`/`Edit` denial tests verify file-tool isolation automatically.
- Any suspected prompt-injection exposure of the harness login triggers `infra/devsandbox/revoke-login.sh` and the security incident runbook (`docs/runbooks/security-incident.md`).
- Unattended and scheduled runs remain strictly `API`-only (`ADR-0042`) and never mount the subscription login.

## Security impact
Makes the residual shell-read risk explicit and bounded to one revocable development subscription login (never production data, tenant secrets, or management access).

## Cost/operational impact
Requires the operator to perform one documented login revoke/re-issue drill during R0-012 / R0-010 verification and whenever a compromise is suspected.

## Migration / rollback
No database migration. Removing `/home/presence-worker/.claude/.credentials.json` immediately disables subscription runs without affecting `API`-class runs.

## Supersedes
None.

## Superseded by
None.
