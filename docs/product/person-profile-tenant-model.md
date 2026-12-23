# Person, Profile and Tenant Model

> **Updated 2026-11-14** for [ADR-0030](../adrs/ADR-0030-operator-run-agency-deployment.md): Presence OS is run by one operator for their own companies and managed clients. It is not sold as a product.

A login belongs to a **Person**. Sign-in is Google sign-in only, by invitation.

## Tenants

A tenant is the isolation and authority boundary for one of the operator's own companies or one managed client. Each tenant isolates:
- limits and budgets;
- connections and secrets;
- knowledge/memory/files;
- browser identities;
- skills and policies;
- usage and workflows;
- audit.

The operator switches between tenants with an explicit context selector, for example:
`Acting as: Company A / Client B / Client C`

## Roles

Platform roles and tenant roles are distinct.

Platform:
- **Operator** (the single owner who runs the deployment).

Tenant:
- Tenant Owner
- Tenant Admin
- Tenant Member
- Client Viewer: read the tenant's properties, content, reports and audit summary;
- Client Requester: Viewer plus submit change requests and connect or disconnect the tenant's external accounts;
- Client Approver: Requester plus approve or reject drafts shown to them;
- Contractor/Delegate.

The operator does not automatically possess tenant business-action authority. For each tenant the operator holds an explicit `TenantAccessGrant` (reason `MANAGED_SERVICE`), created when the tenant is created, and acts in the audited Managed Operator capacity.

No client role can start AI work. A client request creates a queue item for the operator.

## Tenant AI identity
Each tenant owns one stable logical `TenantAIIdentity` / Presence AI. The model behind it is selected by `TenantAIConfiguration` and the platform default; memory, authority and identity do not live in the model instance.

## Digital properties
Each tenant may own multiple `DigitalProperty` records. Property count, runtime and domain limits are per-tenant limits, not identity boundaries.

## Implemented in R0-004 (ADR-0039)
Code: `apps/core/presence_core/identity/`. An individual profile is its own tenant (owner, 2026-11-15).

| Entity | Fields | Isolation |
|---|---|---|
| Person | `id`, `email` (contact only, not unique, never used to match a login), `display_name`, `is_operator`, `is_active`, `created_at`, `tenant_ids`, `session_epoch` (raising it invalidates every session of the person) | not tenant data; found by Google subject through allauth's social account |
| Tenant | `tenant_id`, `name`, `state`, `version`, `created_at` | RLS on its own `tenant_id` |
| Profile | `id`, `tenant`, `kind` (INDIVIDUAL or COMPANY), `name`, `version`, `created_at` | RLS |
| Membership | `id`, `tenant`, `person`, `profile`, `role`, `version`, `created_at`; one per person and profile | RLS; `(tenant_id, profile_id)` composite key |
| Invitation | `id`, `tenant`, `profile`, `email` (lower case), `role`, `grants_operator`, `accepted_by`, `accepted_at`, `granted_membership` (the membership it created, while that exists), `revoked_at`, `expires_at` (7 days; 1 day for operator), `version`, `created_at` | RLS; composite key as above |
| InvitedEmail | `email`, `tenant_ref` | not tenant data; pointer only |

- Roles in R0: OWNER, ADMIN, MEMBER, CLIENT_VIEWER, CLIENT_REQUESTER, CLIENT_APPROVER, CONTRACTOR. Only OWNER and ADMIN may invite, revoke or remove; full permissions are R1-001. A profile's last OWNER cannot be removed, and only an OWNER removes an OWNER or revokes an OWNER invitation. Revoking an accepted invitation removes exactly the membership it created; if that is gone, or the person was already a member, nothing but the invitation changes. An invitation that grants operator is revoked only by an operator while pending, and never through a tenant once accepted. Removing a membership either way raises `session_epoch`, so every session of the person, in every tenant, is signed out on its next request (E-073). allauth's `/accounts/sessions/` is separate: a person ends their own listed sessions there, and the epoch does not change. Revoke and remove act on the acting profile only: once a tenant has several profiles, an admin acts as the invitation's profile to revoke it.
- `Person.tenant_ids` and `InvitedEmail` are pointers, not authority: each row they lead to is re-read under that tenant's RLS context, and tenant tables keep only the R0-003 policy. A stale pointer finds nothing.
- The acting context (person, tenant, profile, membership, role) is resolved on the server for every request and returned by `GET /api/context`. Switch with `POST /api/context/switch`; the switch is audited.
- Endpoints: `GET /api/me`, `GET /api/profiles`, `GET /api/context`, `POST /api/context/switch`, `POST /api/tenants` (operator only), `POST /api/invitations`, `POST /api/invitations/<id>/revoke`, `POST /api/memberships/<id>/remove`. Sign-in and the session list are under `/accounts/`.
- The `TenantAccessGrant` described above arrives with R1-001; in R0 the operator has tenant authority only through an ordinary membership.
