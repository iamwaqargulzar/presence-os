# Implementation Report — R0-004 Identity, Profile and Tenant Kernel

Written 2026-12-01. Spec: [R0-004](../../../specs/R0/R0-004-identity-kernel.md). Decisions: [ADR-0039](../../../docs/adrs/ADR-0039-google-sign-in-and-identity-kernel.md). Design: [person, profile and tenant model](../../../docs/product/person-profile-tenant-model.md), [tenant lifecycle](../../../docs/operations/tenant-lifecycle.md), [identity recovery](../../../docs/operations/identity-recovery.md).

- Starting commit: `219e776` on `feat/R0-003-postgres-rls`; R0-003's review fixes (`15237b2`) merged in afterwards, then `origin/main` at `9f26d7e` (R0-005).
- Resulting commit: the head of branch `feat/R0-004-identity-kernel`. It contains this report, so it cannot name its own hash.
- Execution profile: autonomous side session started by the operator's coordinating session; the owner was away.
- Harness: Claude Code, desktop app.
- Model: Claude Opus 5.5 (`claude-opus-5-5`).
- Reasoning: default for the session.
- Task/spec hash: sha256 `d149b69d1c5ad353d2d8fb34bc755ac036e3f886afbc5e5177353e56e6df508a` of `specs/R0/R0-004-identity-kernel.md` (revision 3).
- Changed files: see `git diff --stat origin/feat/R0-003-postgres-rls..feat/R0-004-identity-kernel`. New: `apps/core/presence_core/identity/` (models, services, adapter, backends, middleware, signals, views, urls, audit, `bootstrap_operator`, tests, migrations 0001 to 0003). Changed: `settings.py`, `urls.py`, `observability.py` (one line: identity log fields), `presence_core/tests.py` (reverse-migration test reapplies all apps), `pyproject.toml`, `uv.lock`, `.env.example`.
- Migrations: `presence_identity` 0001 (tables, forced RLS on tenant, profile, membership and invitation, composite profile keys, per-table grants) 0002 (grants on Django session and allauth tables) and 0003 (`invitation.expires_at`). Reverse tested (`migrate presence_identity zero` and forward again; `presence_core zero` also unapplies identity and allauth).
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
| recycled email on a different Google subject inherits nothing | yes, tested; an unused invitation expires (7 days, 1 for operator; tested); a signed-in person cannot link a second Google account (tested) |
| removing an invitation or membership takes effect on the next request | yes, tested; the person is signed out when no access is left; the last owner cannot be removed (tested) |
| person operates individual and company profiles; sees only their own memberships | yes, tested |
| profile switch audited; switch to a profile without membership denied | yes, tested |
| tenant lifecycle base states | yes; R0 reaches PROVISIONING → ACTIVE, other moves validated (tested) |
| only the operator can create a tenant | yes, tested |
| no implicit operator tenant authority; operator cannot write tenant data without a membership | yes, tested (endpoint 403 and database error without context) |
| acting profile deterministic | yes: session choice if still valid, else the oldest membership (tested) |
| new tenant tables pass the R0-003 isolation suite | yes: CRUD isolation for tenant, profile, membership, invitation; composite key; unprotected-table check passes |
| each audit event recorded once with actor and context | yes for login, failed login, logout, switch, tenant created, membership changed (log line until R0-006) |

## Gates (2026-12-01, `PRESENCE_DB_PORT=15444`, after the review fixes and merging `origin/main` with R0-005)
- `make check`: format, lint, mypy strict (44 files, no issues), unit tests pass.
- `make test-integration`: no missing migrations; 43 core tests and 9 worker tests pass.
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
Independent review, 2026-12-01: [independent-review.md](independent-review.md). Verdict: request changes (1 major, 3 minor, 3 nits). Fixed in this PR. Re-review of `bc760ad` ([re-review.md](re-review.md)) confirmed every fix and found N4, fixed below.

| Finding | Fix | Test |
|---|---|---|
| F1 major: the connect flow links a second Google subject to a signed-in person | adapter refuses every process except login; only the allauth routes in use are mounted (no connections page, no social signup) | `test_connect_cannot_link_a_second_google_account` |
| F2 minor: invitations never expire | `Invitation.expires_at` (7 days, 1 day for operator), filtered in `_pending`, returned by the invite endpoint; expired pointers deleted | `test_expired_invitation_is_refused`, `test_last_owner_cannot_be_removed` (response field) |
| F3 minor: the last owner can be removed | 409 `last_owner`, owner rows locked with `select_for_update` | `test_last_owner_cannot_be_removed` |
| F4 minor: provider error text in audit | only allauth's error codes are logged, anything else as `other` | `test_provider_error_text_is_not_audited` |
| N2 nit: sign-up race leaves a person row | new person, social account and acceptance in one transaction; rolled back and denied when nothing was accepted | `test_invitation_revoked_during_sign_in_leaves_nothing` |
| N4 minor (re-review): the session list returned 500 for a signed-in person | `django.contrib.humanize` installed (allauth's template loads it) | `test_person_lists_and_ends_other_sessions` |
| N1 nit: rate limit keys on `REMOTE_ADDR` | follow-up: set `ALLAUTH_TRUSTED_PROXY_COUNT` with the proxy and shared cache (R0-007/R0-008) | — |
| N3 nit: revoke filters on the acting profile | follow-up: fails safe; noted in the person-profile model doc for multi-profile tenants | — |

## Shortcuts (marked `shortcut:` in code)
- Audit is a structured log line until R0-006 merges; then `append_audit` inside the operation's transaction.
- Rate limit uses allauth's internal API (pinned at 65.22.1) and Django's local-memory cache, so each worker counts alone until a shared cache exists.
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
