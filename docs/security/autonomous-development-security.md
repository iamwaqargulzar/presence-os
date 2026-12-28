# Autonomous Development Security Boundary

> Authoritative addition — 2026-08-10.

## Threat assumption

Model-generated shell/Python/code, repository content, dependency scripts, web content, MCP output and agent extensions may be malicious or simply wrong. Development agents are privileged automation, not trusted human engineers.

Prime Agent's own documentation states its worker/kernel lifecycle is **not a security sandbox** and commands execute with the current user's permissions. OpenHands headless mode is documented as always-approve. Therefore the surrounding environment provides the security boundary.

## Required isolation

Run autonomous development only on a dedicated Worker VM/host or equivalent isolation tier with:
- no Proxmox management access;
- no production database/Redis/Temporal/object-store credentials;
- no Cloudflare/DNS production credentials;
- no tenant OAuth/social/email credentials;
- no platform billing credentials;
- no SSH keys that can reach production;
- deny-by-default management-network access;
- sandboxed code execution (gVisor/container/VM profile as appropriate);
- disposable worktree/build/test resources.

## Docker control-plane warning

A raw Docker socket is effectively a host-control capability. Do not expose an unrestricted host Docker socket to an agent-controlled process/container. If OpenHands Agent Server needs container lifecycle, run it on the dedicated worker host and keep the agent workspace separated from the runtime-manager privilege, or use a narrowly scoped broker/remote sandbox design.

## Network egress

Default development worker policy:
- allow source/dependency registries required for the task through controlled egress;
- block private LAN, metadata endpoints, Proxmox, inference-management ports and production control-plane addresses;
- web research is off unless task policy enables it;
- external content remains untrusted data.

## Supply-chain controls

Agent may not silently broaden dependency trust. Require:
- lockfile changes visible in diff;
- package-source policy;
- secret scan;
- vulnerability/dependency scan;
- license policy where relevant;
- SBOM/provenance generation by release stage;
- review for install scripts/native binaries/high-risk dependencies.

## Spec/test integrity

Worker cannot write protected hidden/security tests or authoritative task/spec controls for the run. Test fixtures and public tests may be modified only when the task explicitly allows it; controller compares protected baseline.

## Session/log hygiene

Prime/OpenHands session events may contain prompts, paths, command output and accidental secrets. Before long-term persistence or sharing:
- redact credential/token/cookie patterns;
- remove home/user-specific paths where not required;
- encrypt sensitive logs at rest;
- apply retention policy;
- never upload/share raw traces by default.

## Autonomous limits

Every run has hard limits for:
- wall time;
- model calls/turns;
- input/output/compute budget;
- tool calls where appropriate;
- root/child agent count;
- child depth;
- retries;
- build/runtime resources.

Hitting a limit means `BUDGET_EXHAUSTED`/`TIMED_OUT`, not success.

## Production boundary

Development agents may produce merge candidates and staging artifacts. They do not receive standing authority to deploy to production. Production promotion remains Release Controller/human-authorized initially, with canary/rollback later.

## Concrete R0-012 Implementation (`dev-worker@1`)

Implemented on the Worker VM (`infra/devsandbox/`, operator runbook [dev-sandbox.md](../runbooks/dev-sandbox.md)):

- **Sandbox profile:** `infra/devsandbox/profiles/dev-worker.v1.json` (`contracts/schemas/sandbox-profile.schema.json`), pinned per run by `<id>@<revision>`. Changing the profile requires a new revision and re-submission.
- **Account and launcher separation ([ADR-0041](../adrs/ADR-0041-separate-sandbox-users-and-root-launcher.md)):** Four dedicated accounts (`presence-devctl`, `presence-worker`, `presence-gate`, `presence-proxy`) and one root-owned launcher (`/usr/local/libexec/presence/run-sandbox`, invoked through `sudo -n` with `!setenv`). Neither workers nor `presence-devctl` have Docker socket access. Every container uses `--runtime=runsc`, `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--pull=never`, and hard cgroup caps (`4` vCPUs, `8192` MB RAM with no swap, `1024` PIDs).
- **Egress allow-list and firewall ([ADR-0044](../adrs/ADR-0044-in-house-egress-proxy.md)):** Subscription workers, `verify`, and gate containers attach only to the `--internal` bridge `presence-sandbox` (`br-presence`, `10.88.0.0/24`, `enable_icc=false`, `10.88.0.1:3128` CONNECT only); `API`-class workers attach only to `presence-sandbox-api` (`br-presence-api`, `10.88.1.0/24`, `enable_icc=false`, `10.88.1.1:3128` + `10.88.1.1:3129`). `infra/devsandbox/sandbox.nft` drops all forwarding and is reloaded on boot by `presence-devsandbox-proxy.service` (`ExecStartPre=+`) and checked by `run-sandbox` before every launch. Allowed hosts in `dev-worker@1`: `pypi.org`, `files.pythonhosted.org`, `registry.npmjs.org`, `nodejs.org`, `deb.debian.org`, `security.debian.org`, `api.osv.dev`, `api.anthropic.com`, `claude.ai`, `platform.claude.com`, `console.anthropic.com`, `api.deepseek.com`, `generativelanguage.googleapis.com`.
- **Credential confinement ([ADR-0042](../adrs/ADR-0042-egress-proxy-api-key-injection.md), [ADR-0043](../adrs/ADR-0043-harness-login-isolation-and-residual-risk.md)):**
  - `API`-class runs never receive API keys in the container; `proxy.py` injects provider keys on `10.88.1.1:3129` from `/etc/presence/proxy/keys/` (`0700`, `presence-proxy`), gated by per-IP leases (`--leases-dir`) and proxy-side per-run request caps.
  - `OPERATOR_SUBSCRIPTION` runs stay on `br-presence` (blocked from `:3129` by nftables), mount `/home/presence-worker/.claude/.credentials.json` read-only, and never enable the API-key proxy; `ClaudeCodeWorkerAdapter` denies `Read`/`Edit` on the login path, while shell-read residual risk is recorded in Proposed ADR-0043 pending owner sign-off and mitigated by artifact redaction and `infra/devsandbox/revoke-login.sh`.
  - `devctl/sandbox.py` runs `credential_sweep` before launch and `verify-inside.py` proves isolation from inside the container (`sandbox-evidence.json`).
- **Hard limits & retention:** Default per-run caps in `dev-worker@1`: `7200` s wall time, `500` model calls, `20,000,000` tokens, `2000` tool calls, `2` children, child depth `1`, `20` retries, USD `5` spend; re-checked at `VERIFYING` so late-turn overruns become `BUDGET_EXHAUSTED` / `TIMED_OUT`. Redacted session artifacts and `provenance.json` are retained for `90` days and pruned by `devctl cleanup`.
