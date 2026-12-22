# ADR-0039 — Google Sign-In by Invitation and the Identity Kernel
Status: Accepted (2026-12-01). Made during R0-004 under the owner's delegation in ADR-0032 and ADR-0033. Independent review on 2026-12-01 requested changes; fixed in the same PR ([review](../../evidence/R0/R0-004/independent-review.md)).

## Context
R0-004 needs sign-in, Person, Tenant, Profile and Membership, and an acting profile resolved on the server for every request. ADR-0030 allows only Google sign-in, by invitation, with no password anywhere. ADR-0033 chose django-allauth with only the Google provider, subject to a dependency review. R0-003 (ADR-0036) gives tenant tables exactly one `tenant_isolation` policy, and its check rejects any other policy, so a person cannot be given a policy that reads their memberships across tenants.

## Decision
1. **Library.** django-allauth 65.22.1 with `socialaccount` and `usersessions`, and only the Google provider. `SOCIALACCOUNT_ONLY` removes allauth's password, signup and email-management views. Review below.
2. **No password.** `Person.set_password` raises; a database check (`person_no_password`) refuses any usable hash; the only authentication backend (`GoogleOnlyBackend`) refuses every credential, so a login form authenticates nobody. Tests prove each.
3. **Identity is the Google subject.** A Person is found through `SocialAccount.uid` (Google `sub`), never by email: email authentication and auto-connect are off, and allauth keeps no email rows. A recycled address on another Google account inherits nothing (E-068). Only the login process is accepted: account connecting (linking a second Google subject) and the redirect process are refused, and only the allauth routes in use are mounted (login, logout, inactive, login cancelled and error, Google, sessions); there is no connections page or social signup form.
4. **Invitation only.** `InvitationOnlyAdapter.pre_social_login` admits a new subject only if Google says its email is verified and a pending invitation matches it. A denial flushes the session and creates no person, social account, email or session row (E-067). A returning person picks up new invitations at each sign-in. An invitation expires after 7 days, or 1 day when it grants operator, so an unused one cannot pass to a later holder of the address. A new person and their social account are saved in one transaction with the acceptance; if the invitation is gone by then, both are rolled back.
5. **Callback protection.** State check, PKCE, `prompt=select_account`; login starts only by POST with a CSRF token. Google's ID token arrives over TLS from the token endpoint, so allauth's state plus PKCE stand in for a separate nonce. OAuth tokens are not stored. Sign-in attempts, including the callback GET, are rate-limited per IP through allauth's internal `ratelimit.consume(..., limit_get=True)`, because the public helper never counts GET.
6. **Pointers, not authority.** Tenant tables keep only the R0-003 policy. Two non-tenant pointer stores say where to look: `Person.tenant_ids` (tenants the person has joined) and `InvitedEmail(email, tenant_ref)` (tenants with a pending invitation for an address). Every row a pointer leads to is re-read inside `tenant_context(tenant_id)`, so a stale or forged pointer finds nothing. Pointers hold no role, profile or name.
7. **Acting context.** `ActingContextMiddleware` resolves `Acting(person, tenant, profile, membership, role)` from current memberships on every request: the session's chosen membership if still valid, otherwise the oldest. A person with no membership who is not the operator is signed out on that request. Tenant-scoped endpoints take the tenant from `request.acting`, never from input. A profile's last OWNER cannot be removed (409 `last_owner`). Invite, revoke and remove lock the profile's memberships and check the caller's own membership and role again under that lock (403 if it was removed or demoted meanwhile).
8. **Operator.** `Person.is_operator` lets a person create tenants and nothing else; tenant data still needs a membership. The flag is set only by an invitation with `grants_operator`, which only the `bootstrap_operator` command creates. There is no `TenantAccessGrant` before R1-001.
9. **Individual profile.** An individual profile is its own tenant (owner, 2026-11-15).
10. **Audit.** Events go through `presence_core.identity.audit.emit_audit(AuditEvent)`, which writes to R0-006's ledger (ADR-0038) in the operation's transaction; a failed audit write rolls the operation back (since 2026-12-22). For sign-in, sign-in denial and profile switch the operation includes the stored session: session change and audit row commit together or not at all.
11. **Session invalidation (E-073, since 2026-12-22).** `Person.session_epoch` is the authority. Sign-in copies it into the session while holding the person's row lock; the middleware signs out any session whose epoch is missing or differs, whatever memberships the person still has and even if they are the operator. Removing a membership, directly or by revoking the invitation that created it, raises the epoch in the same transaction, so every session of the person, in every tenant, ends on its next request, including sessions allauth has no `UserSession` row for. A request already running is not interrupted. Deleting the tracked session rows is only clean-up. allauth's `/accounts/sessions/` is separate self-service: it ends the person's sessions that allauth lists and does not change the epoch.
12. **Revoking invitations (since 2026-12-22).** `Invitation.granted_membership` records the membership an acceptance created; it stays empty when the person was already a member and is cleared when that membership is removed. Revoking removes exactly that membership. If there is none, the invitation is only marked revoked, and no other membership or session is touched. Only an OWNER revokes an OWNER invitation. An invitation with `grants_operator` is platform authority: while pending only an operator who also manages the profile may revoke it, and once accepted no tenant endpoint may. A transaction-scoped advisory lock per tenant and address serializes inviting, accepting, revoking and pointer clean-up; the lock order is address, memberships, invitation, person.

## Dependency review (2026-12-01)
| Package | Licence | Maintenance | Why / duplication |
|---|---|---|---|
| django-allauth 65.22.1 | MIT | active, frequent releases; long security record | OIDC flow, state, PKCE, session list; no other auth library in the repo |
| requests, urllib3, idna, charset-normalizer, certifi | Apache-2.0 / MIT / BSD / MPL-2.0 | widely used | allauth's HTTP client |
| oauthlib | BSD-3-Clause | maintained | OAuth helpers used by allauth |
| pyjwt | MIT | maintained | ID token decoding |
| cryptography, cffi, pycparser | Apache-2.0 or BSD / MIT / BSD | maintained | pyjwt's key handling |

`make audit` reports no known vulnerabilities on 2026-12-01. certifi is MPL-2.0 (file-level copyleft, unmodified use): allowed by ADR-0033's licence policy.

## Alternatives considered
- mozilla-django-oidc or a hand-written OIDC flow: less code to load, but we would own state, PKCE and session listing ourselves; allauth was already chosen by ADR-0033.
- A second `person_access` RLS policy on tenant tables so a person reads their own memberships: rejected by the R0-003 strict policy check and would need a new ADR plus a session-level setting outside `tenancy.py`.
- A SECURITY DEFINER lookup function: flagged by the R0-003 check; hides the access path from RLS.
- Matching people by email: lets a recycled address take over access.

## Consequences
- Membership pointers are not removed when a membership is; a stale pointer costs one empty query per request. Invitation pointers are deleted once nothing is pending for that address in that tenant.
- The rate limit uses Django's cache; with the local-memory cache each worker counts alone. Production needs a shared cache (R0-007/R0-008).
- The internal allauth API in decision 5 must be rechecked on every allauth upgrade.
- The rate limit keys on `REMOTE_ADDR`; behind the planned reverse proxy, set `ALLAUTH_TRUSTED_PROXY_COUNT` together with the shared cache (R0-007/R0-008).
- Invitations, revocations and removals act on the acting profile only; in a tenant with several profiles an admin must act as the invitation's profile to revoke it.
- Every tenant the person joined costs one query per request; fine for one operator and a few clients.
- Deploying migration 0004 signs everyone out once: existing sessions have no epoch. Invitations accepted before it have no recorded membership, so revoking one does not end access; remove the membership instead.
- R0 has no endpoint or command that removes the operator flag.

## Security impact
Password guessing is gone; account takeover risk moves to Google, so the operator's Google account must use two-step verification (E-070). Recovery has no password back door ([identity recovery](../operations/identity-recovery.md)).

## Cost/operational impact
No paid identity provider. One Google OAuth client per environment, set through `PRESENCE_GOOGLE_CLIENT_ID` and `PRESENCE_GOOGLE_CLIENT_SECRET`.

## Migration/rollback
`presence_identity` 0001 to 0004 reverse cleanly (covered by `IdentityMigrationTests`). Reversing 0004 alone drops `session_epoch` and `granted_membership` and keeps people and tenants; run the older code with it. Reversing everything removes every person and tenant; R0 has no production data.
