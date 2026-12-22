# Implementation Report — R0-012 Autonomous Development Sandbox and Supply-Chain Controls

Written 2026-12-22. Spec: [R0-012](../../../specs/R0/R0-012-autonomous-dev-sandbox-supply-chain.md), revision 3 (its "ADR-0030 amendments" section overrides older text). Decisions: ADR-0026, ADR-0027, ADR-0030, ADR-0033 §3, ADR-0040 (Proposed), and new Proposed ADRs [ADR-0041](../../../docs/adrs/ADR-0041-separate-sandbox-users-and-root-launcher.md) through [ADR-0044](../../../docs/adrs/ADR-0044-in-house-egress-proxy.md).

- Starting commit: `5993246` (from PR #10 / R0-011), continued from WIP commit `0ccd745` merged with Django `6.1.4` security patch `b942b38` (PR #13) at `f3be9b1`.
- Resulting commit: head of branch `feat/R0-012-dev-sandbox-supply-chain`. It contains this report, so it cannot name its own hash.
- Execution profile: operator-supervised multi-model development session on the local CachyOS workstation (single working folder, no sibling worktrees). Host/network install scripts were written and offline-tested only; nothing was applied to the workstation or Worker VM.
- Harness: Antigravity (orchestration, integration, CI, final repairs), Claude Code CLI `2.1.353` (host sandbox stack & independent security reviews), Codex CLI `0.179.0` (proxy implementation & independent security reviews).
- Model: Gemini Neon (XHigh) + Claude Opus 5.6 (`claude-opus-5-6`, high/medium) + Codex `gpt-6.3-astra` (high).
- Reasoning: high / XHigh across implementation and adversarial reviews; medium for final targeted verification.
- Task/spec hash: sha256 `49095656edc41e880167ef553cbbf804d1a67fd3e3ed65110610bfd28be7199a` of `specs/R0/R0-012-autonomous-dev-sandbox-supply-chain.md`.
- Changed files: see `git diff --stat main..feat/R0-012-dev-sandbox-supply-chain`.
  - New:
    - `tools/supply_chain_check.py`, `tools/tests/test_supply_chain.py`, `.dockerignore`;
    - `infra/devsandbox/`: `run-sandbox`, `proxy.py`, `verify-inside.py`, `sandbox.nft`, `presence-devsandbox-proxy.service`, `Dockerfile`, `install.sh`, `revoke-login.sh`, `license-reviews.json`, `profiles/dev-worker.v1.json`, `gate-policies/r0-default.v1.json`, `gate-policies/r0-default.v2.json`;
    - `infra/tests/test_devsandbox.py`;
    - `apps/core/presence_core/devctl/sandbox.py`;
    - `contracts/schemas/`: `sandbox-profile.schema.json`, `gate-policy.schema.json`, `run-provenance.schema.json`;
    - `docs/adrs/ADR-0041` through `ADR-0044`, `docs/runbooks/dev-sandbox.md`;
    - `evidence/R0/R0-012/report.md`, `evidence/R0/R0-012/independent-review.md`.
  - Changed:
    - `Makefile`, `tools/ci_run.py`, `tools/gate_selftest.sh`, `.github/protected-paths`, `pyproject.toml`, `uv.lock` (merged `django==6.1.4` from PR #13);
    - `apps/core/presence_core/settings.py`, `apps/core/presence_core/devctl/{adapters.py,contracts.py,controller.py,fake_harness.py,git.py,tests.py}`, `apps/core/presence_core/management/commands/devctl.py`;
    - `contracts/schemas/development-run.schema.json`, `contracts/tests/test_schemas.py`;
    - `CHANGELOG.md`, `docs/ai/code-provenance-and-dependencies.md`, `docs/operations/development-controller.md`, `docs/security/autonomous-development-security.md`, `docs/handoff/STATUS.md`, `docs/handoff/log/2026-12-22-r0-012-complete.md`, compiled docs (`docs/INDEX.md`, `docs/MASTER_SPEC.md`, `docs/COMPLETE_CONTEXT_EXPORT.md`).
- Dependencies: none added for R0-012. All new host, proxy, launcher, verification, and supply-chain tools use the Python 3.12+ standard library only (`ast.parse(..., feature_version=(3, 12))` verified by unit test). Prerequisite security patch PR #13 (`b942b38`) bumped `django` `6.1.3 → 6.1.4` (`make audit` reports 0 vulnerabilities).
- Migrations: none.
- Rollback: revert the PR branch. No database schema changes were added and no Worker VM host state is changed until the operator runs `infra/devsandbox/install.sh`.

## What was built

- **Versioned contracts and policies** (started in `0ccd745`, completed here):
  - `infra/devsandbox/profiles/dev-worker.v1.json` (gVisor `runsc`, read-only root, non-root `presence-worker`/`presence-gate`, no Docker socket, explicit egress allow-list including Anthropic, DeepSeek, and Google/Gemini hosts, resource limits, 90-day retention).
  - `infra/devsandbox/gate-policies/r0-default.v1.json` and `r0-default.v2.json` (adds `make supply-chain` and `python3 tools/supply_chain_check.py`).
  - Schemas `sandbox-profile.schema.json`, `gate-policy.schema.json`, `run-provenance.schema.json`, and updated `development-run.schema.json`.
- **Supply-chain gate (`tools/supply_chain_check.py`):**
  - Enforces official PyPI/npm registries, SHA-256 hashes in `uv.lock`, full base64 byte-length SRI hashes (`sha256`/`sha384`/`sha512`) in `pnpm-lock.yaml`, `.venv` reconciliation against `uv.lock`, `.npmrc` and `pnpm-workspace.yaml` policy checks, ADR-0033 license policy with order-independent SPDX parsing and protected `infra/devsandbox/license-reviews.json`, npm install-script refusal, `@sha256:` image pinning across Compose/Dockerfiles/Makefile/workflows (including `COPY --from=`, `# syntax=`, `${VAR:-default}`, and fail-closed unresolved `${VAR}`), and a Docker-free workspace secret scan.
  - Wired into `Makefile` (`make supply-chain`), `tools/ci_run.py` (`supply-chain` stage), and `tools/gate_selftest.sh` (clean baselines + seeded GPL-3.0-only, vulnerable Django 4.2.0, and credential rejections).
  - Hardened `.github/protected-paths` (including `GNUmakefile`, `makefile`, `infra/devsandbox/*`, `tools/supply_chain_check.py`, `apps/core/presence_core/devctl/*`, and package-manager configs) and fixed `tools/ci_run.py` to diff with `-z --no-renames` against patterns read from the base commit.
- **Host sandbox stack (`infra/devsandbox/`):**
  - `run-sandbox`: root-owned (`0755`) launcher invoked exclusively via `sudo` by `presence-devctl`; fail-closed UUID/cwd/profile/firewall validation; symlink-safe `fwalk`/`O_NOFOLLOW`/`fchmod` cross-UID permission repair before launch and after `stop`; persistent `claude-state` mount + uid/gid-owned tmpfs `HOME`; read-only `.git` and `/etc/presence/controller-settings.json` mounts; locked static IP + `/run/presence-proxy/leases/<ip>.json` allocation and cleanup; separate bridges (`presence-sandbox` vs `presence-sandbox-api`) and `NO_PROXY=localhost,127.0.0.1,10.88.1.1` on API runs.
  - `proxy.py`: stdlib dual-listener service (`10.88.0.1:3128` + `10.88.1.1:3128` CONNECT allow-list with DNS-rebinding/private-CIDR IP pinning, and `10.88.1.1:3129` key-injecting reverse proxy for Anthropic, DeepSeek, and Google/Gemini reading keys per request from `/etc/presence/proxy/keys/`), per-IP lease authorization, per-run request cap (`429`), request-smuggling refusal, Google query-param stripping, structured JSON logs with `run_id` and zero secret leakage.
  - `verify-inside.py`: in-container verification checking credential sweep, `gate_home_isolated`, read-only root, runtime sockets, non-root UID, private/Data/Core/gateway/inference unreachability, `api_proxy_blocked` on subscription runs, HTTP `403` on denied egress, and HTTP `200` on allowed egress.
  - `sandbox.nft`, `presence-devsandbox-proxy.service` (`ExecStartPre=+/usr/sbin/nft -f ...`, strict systemd hardening), digest-pinned `Dockerfile`, operator-only `install.sh` (Docker `>= 25.0.5`, `runsc`, 4 UIDs `21000..21003`, two `--internal` `enable_icc=false` networks, `tmpfiles.d`, `visudo -cf`), and `revoke-login.sh`.
- **Controller & adapter hardening (`apps/core/presence_core/devctl/`):**
  - Mandatory pre-launch `verify_sandbox` enforcing JSON contract, `credential_class`, and all required checks; `SAFE_GIT_FLAGS` and `-z --no-renames` in `git.py`; `events.jsonl` and `controller-settings.json` moved outside worker-writable `session/` with `O_NOFOLLOW`; `_stop_sandbox` ordered before `stop_tree`/`kill_run_processes` and wired into `HandshakeError` and `_run_interruptible` gate/verify timeouts (tolerating `PermissionError` on root-owned `sudo` children); fail-closed `scrub_artifacts` + redacted `changes.diff` + `claude-state` scrubbing; cumulative `_over_limit` across resumes; `cleanup_orphans` / `manage.py devctl cleanup`.

## Tests

All tests and deterministic gates ran locally on the final working tree on 2026-12-22:

| Stage / Command | Result |
|---|---|
| `static` (`ruff format --check`, `biome format`, `ruff check`, `biome lint`, `mypy` on 84 files, `tsc --noEmit`) | passed (0 issues) |
| `unit` (105 core unit tests, 3 schema tests, 17 supply-chain tests, 35 devsandbox tests including live loopback proxy/launcher/lease/symlink/py312 tests, web tests) | passed |
| `integration` (108 Django/PostgreSQL/RLS/devctl integration tests including kill drills, handshake/gate-timeout sudo tests + 9 Temporal worker integration tests) | passed |
| `security` (`uv audit` 0 vulns, `pnpm audit` 0 vulns, `gitleaks` 0 leaks) | passed |
| `supply-chain` (`make supply-chain`: python=35/lock=36, npm=32/lock=109, images=6, secrets_scanned=466, reviews_used=5, violations=0) | passed |
| `protected-paths` (`tools/ci_run.py protected-paths`) | passed locally; verified fail-closed against `main` in review |
| `gate-selftest` (`tools/gate_selftest.sh`: all 12 seeded negative checks including `uv audit`, `scan-staged`, and GPL `supply-chain`) | passed |
| `python3 tools/build_docs.py` | `links: ok` |

## Security checks

- Zero production or client secrets in code, tests, fixtures, or container environments (`gitleaks` + workspace scanner clean).
- Zero API keys inside worker containers (`ADR-0042`); subscription login never mounted on API or gate containers (`ADR-0043`); `presence-devctl` has no `docker` group membership (`ADR-0041`).
- Two independent read-only adversarial reviews (Codex `gpt-6.3-astra` high + Claude Code `claude-opus-5-6` high) plus post-repair re-reviews closed all code-level privilege-escalation, symlink, `sudo`-kill, timeout, firewall-check, lease-race, evidence-contract, and supply-chain findings. Full log: [independent-review.md](independent-review.md).

## Acceptance criteria

| Criterion (R0-012 rev 3 + ADR-0030 amendments) | Status | Notes |
|---|---|---|
| Versioned sandbox profile, gate policies, provenance schemas | **yes** | `dev-worker@1`, `r0-default@1/@2`, 4 JSON schemas tested |
| Unsandboxed runs refused by default (`allow_unsandboxed=False`) | **yes** | `controller.verify_sandbox` + unit/integration tests |
| Separate Unix users + root-only launcher (no `docker` group on controller) | **yes (code & offline tests)** | Proposed `ADR-0041`; operator applies `install.sh` on VM 140 |
| Egress proxy allow-list, DNS-rebinding/SSRF checks, structured logging | **yes (code & loopback tests)** | Proposed `ADR-0044`; 35 tests in `test_devsandbox.py` |
| API-key injection at host proxy; zero API keys in sandbox | **yes (code & loopback tests)** | Proposed `ADR-0042`; dual bridges + lease auth + request cap |
| Subscription login isolation (`:ro`, never on API/gate, revoke script) | **partial — owner ADR decision** | `ADR-0043` records same-UID shell-read residual risk vs rev 3 wording; awaiting owner acceptance/amendment |
| Pre-launch credential sweep + fail-closed session artifact scrubbing | **yes** | `devctl/sandbox.py`, `verify-inside.py`, regression tests |
| Cumulative tool-call / token / wall-time / USD limits + kill drills | **yes (offline/fake harness)** | Live Worker VM container kill drill open |
| Supply-chain gate (`uv.lock`, `pnpm-lock.yaml`, licenses, `@sha256:`, secrets) | **yes** | `make supply-chain`, CI stage, `gate_selftest.sh` GPL seed |
| Per-run `provenance.json` + 90-day retention + `devctl cleanup` | **yes** | `write_provenance`, `cleanup_orphans`, `devctl.provenance_written` |
| **DoD:** Live `runsc` `verify-inside.py` evidence on Worker VM | **open (Worker VM)** | Requires operator run on VM 140 (commands below) |
| **DoD:** Live revoke/re-issue drill (`revoke-login.sh`) | **open (Worker VM)** | Requires operator run on VM 140 |
| **DoD:** Live container kill drill + measured build/startup overhead | **open (Worker VM)** | Requires operator run on VM 140 |
| **DoD:** Independent security review of sandbox & supply-chain code | **yes** | Codex `gpt-6.3-astra` + Claude Opus 5.6 ([independent-review.md](independent-review.md)) |

## Operator Worker VM commands (run on VM 140 after reviewing PR & ADRs)

Follow [docs/runbooks/dev-sandbox.md](../../../docs/runbooks/dev-sandbox.md) on the Worker VM (`VM 140`, Docker Engine `>= 25.0.5` + `runsc` + `nftables`):

```bash
# 1. Independently verify SHA-256 digests of uv 0.13.10, pnpm 12.23.0, and Node 26.13.1, then build:
docker build -f infra/devsandbox/Dockerfile -t presence/dev-worker:v1 \
  --build-arg UV_SHA256=<sha256> --build-arg PNPM_SHA256=<sha256> --build-arg NODE_SHA256=<sha256> .

# 2. Install users, launcher, proxy, sudoers, tmpfiles.d, Docker networks, and nftables:
sudo infra/devsandbox/install.sh

# 3. Populate development-only API keys (0600, presence-proxy) and/or Claude login (0600, presence-worker), then verify:
TEST_RUN_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
sudo -u presence-devctl sudo -n /usr/local/libexec/presence/run-sandbox verify --credential-class subscription "$TEST_RUN_ID"
sudo -u presence-devctl sudo -n /usr/local/libexec/presence/run-sandbox verify --credential-class api "$TEST_RUN_ID"

# 4. Run the login revocation drill and save redacted evidence under evidence/R0/R0-012/:
sudo infra/devsandbox/revoke-login.sh
```

## Reviewer

Independent reviews by Codex (`gpt-6.3-astra`, high) and Claude Code (`claude-opus-5-6`, high/medium) on 2026-12-22; full history in [independent-review.md](independent-review.md). Draft PR awaits owner review, protected-path label (`owner-approved-protected-change`, applied only by the owner), and decisions on Proposed ADRs 0041–0044.

## Cost/tokens/cache

Not totaled across CLI sessions; all automated tests use the fake harness and loopback servers with zero live provider API spend.

## Known limitations

- **Worker VM hardware verification open:** gVisor `runsc` runtime, real `sudo` UID transitions, reboot `nftables` persistence, real Claude/Prime API-mode handshake behavior (`ANTHROPIC_BASE_URL` without a raw key in container env), live `revoke-login.sh`, and live container kill drills have not run on VM 140 yet.
- **20 GB worktree disk quota:** `dev-worker.v1.json` declares `disk_gb: 20` and `run-sandbox` bounds all `tmpfs` mounts, but bind-mounted Git worktrees do not yet enforce a host XFS/ext4 project quota.
- **Proxy request-cap persistence & dollar metering:** `proxy.py`'s per-run 500-request cap is held in memory (resets on proxy service restart) and does not meter provider USD directly (tracked cumulatively in `devctl/controller.py`; full response-body metering deferred to R1 per `ADR-0042`).
- **Fresh verification worktree dependencies in gate container:** `r0-default.v2.json` runs `make check` in a fresh detached worktree; on the Worker VM, either pre-warmed `.venv`/`node_modules` caches or a bootstrap step in the gate image/cache is needed before running `r0-default@2` inside the container.
- **CI workflow self-modification boundary:** GitHub Actions executes `tools/ci_run.py` from the PR checkout; base-commit protected-path enforcement should also be checked in the workflow YAML before invoking PR scripts (owner-approved `.github/*` change).
- **Pre-existing non-R0-012 observations:** `devctl/views.py` operator endpoints now authorize `Person.is_operator` from R0-004 even though older module docstrings still mention 403; `identity/audit.py` remains on its R0-004 shim.

## Docs updated

`docs/adrs/ADR-0041-separate-sandbox-users-and-root-launcher.md`, `docs/adrs/ADR-0042-egress-proxy-api-key-injection.md`, `docs/adrs/ADR-0043-harness-login-isolation-and-residual-risk.md`, `docs/adrs/ADR-0044-in-house-egress-proxy.md`, `docs/runbooks/dev-sandbox.md`, `docs/operations/development-controller.md`, `docs/security/autonomous-development-security.md`, `docs/ai/code-provenance-and-dependencies.md`, `CHANGELOG.md`, `docs/handoff/STATUS.md`, `docs/handoff/log/2026-12-22-r0-012-complete.md`, `docs/INDEX.md`, `docs/MASTER_SPEC.md`, `docs/COMPLETE_CONTEXT_EXPORT.md`.
