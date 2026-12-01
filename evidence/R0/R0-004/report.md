# Implementation Report — R0-004 Identity, Profile and Tenant Kernel

Written 2026-12-01. Spec: [R0-004](../../../specs/R0/R0-004-identity-kernel.md). Decisions: [ADR-0039](../../../docs/adrs/ADR-0039-google-sign-in-and-identity-kernel.md). Design: [person, profile and tenant model](../../../docs/product/person-profile-tenant-model.md), [tenant lifecycle](../../../docs/operations/tenant-lifecycle.md), [identity recovery](../../../docs/operations/identity-recovery.md).

- Starting commit: `219e776` on `feat/R0-003-postgres-rls`; R0-003's review fixes (`15237b2`) merged in afterwards.
- Resulting commit: the head of branch `feat/R0-004-identity-kernel`. It contains this report, so it cannot name its own hash.
- Execution profile: autonomous side session started by the operator's coordinating session; the owner was away.
- Harness: Claude Code, desktop app.
- Model: Claude Opus 5.5 (`claude-opus-5-5`).
- Reasoning: default for the session.
- Task/spec hash: sha256 `d149b69d1c5ad353d2d8fb34bc755ac036e3f886afbc5e5177353e56e6df508a` of `specs/R0/R0-004-identity-kernel.md` (revision 3).
- Changed files: see `git diff --stat origin/feat/R0-003-postgres-rls..feat/R0-004-identity-kernel`. New: `apps/core/presence_core/identity/` (models, services, adapter, backends, middleware, signals, views, urls, audit, `bootstrap_operator`, tests, migrations 0001 and 0002). Changed: `settings.py`, `urls.py`, `observability.py` (one line: identity log fields), `presence_core/tests.py` (reverse-migration test reapplies all apps), `pyproject.toml`, `uv.lock`, `.env.example`.
- Migrations: `presence_identity` 0001 (tables, forced RLS on tenant, profile, membership and invitation, composite profile keys, per-table grants) and 0002 (grants on Django session and allauth tables). Reverse tested (`migrate presence_identity zero` and forward again; `presence_core zero` also unapplies identity and allauth).
- Rollback: revert the branch; R0 has no production data.

## What was built
- Person (a login, bound to the Google subject), Tenant with lifecycle states, Profile (individual or company), Membership with base roles, Invitation.
- Google sign-in by invitation only through django-allauth; no password login anywhere.
- Acting context resolved on the server on every request; endpoints for current person, operable profiles, context, switch, tenant creation, invitations, revocation and membership removal, with optimistic `version` checks.
- `bootstrap_operator` management command; audit events through a narrow interface for R0-006.

## Acceptance criteria
| Criterion | Result |
|---|---|
| no endpoint accepts a password | yes: password URLs return 404, the login form authenticates nobody, the database refuses a usable hash (tested) |
| uninvited Google account creates no user, session or tenant-visible record | yes, tested (also for an unverified email) |
| recycled email on a different Google subject inherits nothing | yes, tested |
| removing an invitation or membership takes effect on the next request | yes, tested; the person is signed out when no access is left |
| person operates individual and company profiles; sees only their own memberships | yes, tested |
| profile switch audited; switch to a profile without membership denied | yes, tested |
| tenant lifecycle base states | yes; R0 reaches PROVISIONING → ACTIVE, other moves validated (tested) |
| only the operator can create a tenant | yes, tested |
| no implicit operator tenant authority; operator cannot write tenant data without a membership | yes, tested (endpoint 403 and database error without context) |
| acting profile deterministic | yes: session choice if still valid, else the oldest membership (tested) |
| new tenant tables pass the R0-003 isolation suite | yes: CRUD isolation for tenant, profile, membership, invitation; composite key; unprotected-table check passes |
| each audit event recorded once with actor and context | yes for login, failed login, logout, switch, tenant created, membership changed (log line until R0-006) |

## Gates (2026-12-01, `PRESENCE_DB_PORT=15444`)
- `make check`: format, lint, mypy strict (34 files, no issues), unit tests pass.
- `make test-integration`: no missing migrations; 37 tests pass.
- `make scan-secrets`: no leaks.
- `tools/gate_selftest.sh`: all gates reject seeded violations.
- `make audit`: no known vulnerabilities.
- Tests never call Google: the requests session is replaced by a fake that serves a locally signed ID token and asserts every URL is Google's token endpoint.

## Security checks
- No OAuth client ID or secret in the repository; `.env.example` has empty placeholders. Tests use a fake client ID and a signing key marked not a secret.
- OAuth tokens not stored; no emails, tokens or names in audit detail or logs.
- Sign-in callback: state and PKCE checked, login started only by POST with CSRF, attempts rate-limited including the callback GET (tested: 429).
- Tenant tables keep only the R0-003 policy. Cross-tenant lookups use pointer tables re-read under each tenant's RLS (ADR-0039 decision 6); a test proves a pointer to a foreign tenant finds nothing.

## Reviewer
**Independent review of the authentication and context-resolution code is pending.** The spec's definition of done requires it before merge. Points for the reviewer: the pointer design (ADR-0039 decision 6), the internal allauth rate-limit call, `InvitationOnlyAdapter`, `ActingContextMiddleware` and `accept_invitations`.

## Shortcuts (marked `shortcut:` in code)
- Audit is a structured log line until R0-006 merges; then `append_audit` inside the operation's transaction.
- Rate limit uses allauth's internal API (pinned at 65.22.1) and Django's local-memory cache, so each worker counts alone until a shared cache exists.
- An invitation revoked between the two adapter steps leaves a person with no access; the middleware signs them out on the next request.
- Membership pointers are not removed with the membership (harmless, one empty query).
- Two concurrent sign-ins for the same address can race on deleting an invitation pointer; the worst case is a leftover pointer.

## Cost/tokens/cache
Not measured; the desktop session does not expose usage to the worker. No paid service used.

## Known limitations
- `TenantAccessGrant`, full RBAC and break glass are R1-001; an operator whose only-owner Google account is lost cannot regain existing tenants in R0 (documented in identity recovery).
- `bootstrap_operator` is a runtime command and must run without `PRESENCE_DB_MIGRATOR_PASSWORD`.
- R0-006 merge: replace `request.log_fields` with R0-006's `correlate(...)` and swap the audit shim body.
- Primary-key existence oracle (R0-003 F4) applies here too; IDs are server-generated only.

## Docs updated
ADR-0039, `docs/product/person-profile-tenant-model.md`, `docs/operations/tenant-lifecycle.md`, new `docs/operations/identity-recovery.md`, `docs/security/database-tenancy-rls.md`, `docs/DECISION_REGISTER.md`, `CHANGELOG.md`, compiled exports.
