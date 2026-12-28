# Architecture Decision Records

Current as of 2026-12-23.

Accepted decisions in this directory are authoritative unless superseded by a later accepted ADR.

Use the [ADR template](../../templates/ADR_TEMPLATE.md) for new decisions.
- Status
- Context
- Decision
- Alternatives
- Consequences
- Security/cost/operational impact
- Migration/rollback if relevant
- Supersedes / Superseded by

## Index

Titles and statuses are read from each file; the file controls if they differ. "Amended" and "Superseded in part" mean the rest of the ADR is still in force.

| ADR | Title | Status |
|---|---|---|
| [ADR-0001](ADR-0001-modular-monolith.md) | Modular Monolith First | Accepted |
| [ADR-0002](ADR-0002-action-broker.md) | Action Broker Is the Side-Effect Boundary | Accepted |
| [ADR-0003](ADR-0003-ai-cannot-mint-authority.md) | AI Interpretation Cannot Mint Authority | Accepted |
| [ADR-0004](ADR-0004-postgres-rls.md) | Shared PostgreSQL + Row Level Security | Accepted |
| [ADR-0005](ADR-0005-temporal.md) | Temporal for Durable Workflows | Accepted |
| [ADR-0006](ADR-0006-cloudflare-tunnel-first.md) | Cloudflare Tunnel First, Static-Origin Ready | Accepted |
| [ADR-0007](ADR-0007-random-hostnames.md) | Random Canonical Platform Hostnames | Accepted |
| [ADR-0008](ADR-0008-domain-isolation.md) | Separate Registrable Domains for Control and Tenant Content | Accepted |
| [ADR-0009](ADR-0009-four-vm-proxmox.md) | Lean Four-VM Proxmox Layout | Accepted |
| [ADR-0010](ADR-0010-private-inference.md) | Private Inference Gateway | Amended by ADR-0030 (2026-11-14): the inference host is optional |
| [ADR-0011](ADR-0011-canonical-knowledge.md) | External Observation Is Not Canonical Truth | Accepted |
| [ADR-0012](ADR-0012-execution-profile.md) | Benchmark Execution Profiles, Not Models Alone | Superseded in part by ADR-0025: the integration priority |
| [ADR-0013](ADR-0013-local-cloud-ai.md) | AI Capability Gateway with Local/Cloud Routing | Accepted |
| [ADR-0014](ADR-0014-context-compiler.md) | Context Compiler Instead of Full-History Resend | Accepted |
| [ADR-0015](ADR-0015-openbao-before-beta.md) | Dedicated Secrets Boundary Before Public Beta | Accepted |
| [ADR-0016](ADR-0016-gvisor-untrusted-code.md) | gVisor for Untrusted Code/Build Workers | Accepted |
| [ADR-0017](ADR-0017-r0-r5-release-sequence.md) | Six-Release Delivery Sequence | Accepted |
| [ADR-0018](ADR-0018-customer-ownership.md) | Customer Owns and Can Export Presence | Accepted |
| [ADR-0019](ADR-0019-resource-governor.md) | Resource Governor Separate from Cost Governor | Accepted |
| [ADR-0020](ADR-0020-voice-first-not-only.md) | Voice-First, Not Voice-Only | Accepted |
| [ADR-0021](ADR-0021-digital-property-first-class.md) | DigitalProperty Is a First-Class Tenant Resource | Accepted |
| [ADR-0022](ADR-0022-stable-tenant-ai-identity.md) | Stable Tenant AI Identity Separate from Model | Accepted |
| [ADR-0023](ADR-0023-ai-tier-not-model-name.md) | Commercial AI Tiers Map to Replaceable Model Profiles | Superseded in part by ADR-0030 (2026-11-14): plans and commercial tiers no longer exist |
| [ADR-0024](ADR-0024-run-session-model-pinning.md) | Pin Effective Model Profile Per Run/Session | Accepted |
| [ADR-0025](ADR-0025-openhands-prime-development-factory.md) | OpenHands Controller + Prime Worker | Accepted |
| [ADR-0026](ADR-0026-deterministic-development-orchestration.md) | Deterministic Development Orchestration by Default | Accepted |
| [ADR-0027](ADR-0027-autonomous-agents-no-production-secrets.md) | Autonomous Development Agents Receive No Production Secrets | Accepted |
| [ADR-0028](ADR-0028-development-run-pins-spec-and-start-commit.md) | Development Runs Pin Spec Hash and Start Commit | Accepted |
| [ADR-0029](ADR-0029-production-ai-auth-separate-from-development-subscriptions.md) | Production Tenant AI Auth Is Separate from Development Harness Auth | Accepted, narrowed by ADR-0030 (2026-11-14) |
| [ADR-0030](ADR-0030-operator-run-agency-deployment.md) | Operator-Run Agency Deployment, Not a Sold Product | Accepted (2026-11-14) |
| [ADR-0031](ADR-0031-postiz-self-hosted-social-publishing.md) | Postiz as a Self-Hosted Social Publishing Service | Withdrawn (2026-11-14); the file holds the replacement decision |
| [ADR-0032](ADR-0032-toolchain-versions-and-repository.md) | Toolchain Versions, Package Managers and Repository | Accepted (2026-11-14) |
| [ADR-0033](ADR-0033-technical-defaults-for-r0-and-r1.md) | Technical Defaults for R0 and R1 | Accepted (2026-11-15) |
| [ADR-0034](ADR-0034-r0-001-tooling-choices.md) | R0-001 Tooling Choices and Node Without Corepack | Accepted (2026-11-25) |
| [ADR-0035](ADR-0035-ci-pipeline-and-protected-paths.md) | CI Pipeline, Result Contract and Protected Paths | Accepted (2026-11-25) |
| [ADR-0036](ADR-0036-postgres-roles-and-tenant-context.md) | PostgreSQL Roles, Tenant Context and Forced RLS | Accepted (2026-11-25) |
| [ADR-0037](ADR-0037-temporal-foundation.md) | Temporal Foundation: Pins, Development Server and Payload Rules | Accepted (2026-11-25) |
| [ADR-0038](ADR-0038-audit-and-trace-correlation.md) | Audit Schema, Redaction and Trace Correlation | Accepted (2026-11-25) |
| [ADR-0039](ADR-0039-google-sign-in-and-identity-kernel.md) | Google Sign-In by Invitation and the Identity Kernel | Accepted (2026-12-01) |
| [ADR-0040](ADR-0040-in-repo-development-controller.md) | In-Repo Deterministic Development Controller | Proposed (2026-12-02); the owner has not decided |

- ADR-0032 originally specified a private repository. ADR-0035 (decision 5) records that the owner made it public on 2026-11-25.
- ADR-0041 to ADR-0044 (development sandbox accounts, API-key proxy, harness login risk, in-house egress proxy) are **Proposed** in PR #14 (R0-012). Their files are not on `main` until that pull request merges; add their rows then.
- ADR-0045 (identity transactional audit ledger, `session_epoch`, and scoped invitation revocation, amending ADR-0039) is **Proposed** in PR #15 (`338913d`). Its file is not on `main` until PR #15 merges; add its row then.
