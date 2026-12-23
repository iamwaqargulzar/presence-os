# ADR-0045 — Identity Transactional Audit Ledger, Session Epoch, and Invitation Revocation
Status: Proposed (2026-12-23). Amends accepted [ADR-0039](ADR-0039-google-sign-in-and-identity-kernel.md) (2026-12-01) following R0-006 audit ledger merge and E-073 session-invalidation hardening.

## Context
[ADR-0039](ADR-0039-google-sign-in-and-identity-kernel.md) is accepted and immutable under [DOCUMENTATION_STANDARDS.md](../DOCUMENTATION_STANDARDS.md). When R0-004 landed before R0-006, identity audit events used a structured-log shim and `ActingContextMiddleware` signed a person out only when they had zero remaining memberships. After R0-006 ([ADR-0038](ADR-0038-audit-and-trace-correlation.md)) merged, two gaps remained:
1. Identity mutations and session transitions needed transactional writes to the append-only audit ledger so a failed audit write rolls back the operation.
2. Removing one membership (or revoking an accepted invitation) had to immediately invalidate all sessions of that person across every tenant, even if the person still belonged to another tenant or held `is_operator`, and even if a session was absent from allauth's `UserSession` table (E-073).

## Decision
1. **Transactional audit ledger (amends ADR-0039 §10).** Identity events flow through `presence_core.identity.audit.emit_audit(AuditEvent)` into R0-006's append-only audit ledger ([ADR-0038](ADR-0038-audit-and-trace-correlation.md)) inside the operation's database transaction; a failed audit write rolls back the operation. For sign-in, sign-in denial, logout, and profile switch, the stored session mutation and audit row commit together or not at all.
2. **Session epoch authority for E-073 (amends ADR-0039 §7).** `Person.session_epoch` is the single authority for session validity. Sign-in copies `Person.session_epoch` into the session while holding the person's row lock. `ActingContextMiddleware` signs out any session whose epoch is missing or differs from `Person.session_epoch`, regardless of remaining memberships or `Person.is_operator`. Removing a membership—directly or by revoking the accepted invitation that created it—increments `Person.session_epoch` in the same transaction so every session of the person, in every tenant, terminates on its next request (including sessions without an allauth `UserSession` row). Deleting tracked session rows is clean-up only; an in-flight request is not interrupted. allauth's `/accounts/sessions/` remains self-service for listed sessions and does not alter `session_epoch`.
3. **Scoped invitation revocation and lock discipline (amends ADR-0039 §7).** `Invitation.granted_membership` (composite FK on `(tenant_id, granted_membership_id)`) records the exact membership created when an invitation is accepted; it stays empty when the person was already a member and clears when that membership is removed. Revoking an invitation removes only that recorded membership; if none exists, the invitation is marked revoked without touching other memberships or sessions. Only an `OWNER` may revoke an `OWNER` invitation. An invitation with `grants_operator` represents platform authority: while pending, only an operator who also manages the profile may revoke it; once accepted, no tenant endpoint may revoke it. Invite, revoke, and remove lock the profile's memberships and re-verify the caller's own membership and role under that lock (returning `403` if removed or demoted concurrently). A transaction-scoped advisory lock per tenant and email address serializes inviting, accepting, revoking, and `InvitedEmail` pointer clean-up; the fixed lock order is address, memberships, invitation, person.

## Alternatives considered
- **Editing ADR-0039 in place:** Rejected because [DOCUMENTATION_STANDARDS.md](../DOCUMENTATION_STANDARDS.md) treats accepted ADRs as immutable; amendments belong in a new ADR.
- **Relying solely on deleting allauth `UserSession` rows:** Rejected because untracked sessions (or sessions written concurrently with revocation) could survive revocation, violating E-073.
- **Deleting any matching `(person, profile)` membership when revoking an old invitation:** Rejected because revoking a stale or duplicate invitation could remove a newer, independently granted membership.

## Consequences
- Deploying `presence_identity` migration `0004_session_epoch_and_granted_membership` signs everyone out once because pre-migration sessions carry no epoch.
- Invitations accepted before migration `0004` have no `granted_membership`; revoking them marks the invitation revoked without removing existing access (operators remove the membership directly).
- R0 still has no endpoint or command that removes `Person.is_operator`.

## Security impact
- Closes E-073 across multi-tenant and operator accounts without weakening tenant RLS policies.
- Prevents unaudited logins, logouts, profile switches, and membership changes by binding session storage and audit inserts into one atomic database transaction.
- Eliminates TOCTOU role-check races during concurrent membership removal or demotion.

## Cost/operational impact
No new services or dependencies. Adds one integer column (`session_epoch`) on `Person`, one nullable composite-FK reference (`granted_membership`) on `Invitation`, and one transactional advisory lock per `(tenant_id, email)` during invitation mutations.

## Migration / rollback
`presence_identity` migrations `0001` through `0004` reverse cleanly (covered by `IdentityMigrationTests`). Reversing `0004` alone drops `session_epoch` and `granted_membership` while preserving people and tenants; deploy the previous application revision alongside a rollback of `0004`.

## Supersedes
Amends §7 and §10 of [ADR-0039](ADR-0039-google-sign-in-and-identity-kernel.md) once accepted.

## Superseded by
None.
