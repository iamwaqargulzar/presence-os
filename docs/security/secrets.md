# Secrets Management

Current as of 2026-12-22.

Bring a proper secrets boundary in before public beta with real customer integrations.

[ADR-0033](../adrs/ADR-0033-technical-defaults-for-r0-and-r1.md) selects OpenBao. The [R0-008 tests](../../apps/core/presence_core/test_secret_broker.py) use a fake server. Live deployment remains unverified.

## Requirements

- namespace/separate tenant and platform secrets;
- least-privilege policies;
- audit;
- rotation where supported;
- revocation/expiry;
- short-lived capabilities/tokens when possible;
- never expose raw secrets to model context;
- never log bearer tokens/passwords;
- do not scatter encrypted credential columns throughout application modules.

## Secrets Broker

Application modules request a capability/reference, not direct database secret material wherever practical.

Production coding agents and untrusted workers have no production secret access.

## Implementation (R0-008)

The [broker](../../apps/core/presence_core/secret_broker.py) stores [secret references](../../contracts/schemas/secret-reference.schema.json) in `presence_core_secretreference` under forced RLS.

- Business tables keep a `SecretReference` (backend, path, version). They never hold the value.
- Values live in OpenBao KV version 2 (ADR-0033) at `tenants/<tenant_id>/<property or _tenant>/<environment>/<name>`. Every tenant, property and environment has its own namespace (E-022).
- `resolve()` returns a `SecretValue`. Its str, repr, format, pickling and JSON output never show the value; only `reveal()` returns it, at the point of use.
- Successful creates and revocations record the actor. Resolution records the caller and purpose on success, denial or store failure. The audit excludes the value.
- It fails closed:
  - another tenant's reference, a revoked reference, and a reference whose path points outside its own namespace are all denied;
  - if OpenBao is unreachable, the resolve fails;
  - error messages never include the value or OpenBao's response body.
- The database permits only one state change by UPDATE, from not revoked to revoked (trigger `secretreference_guard`); its backend, path, version and names never change.
- `create()` writes the OpenBao path with check-and-set 0, so a path is written once; two racing creates cannot both succeed.
- Follow the [rotation runbook](../runbooks/secrets-rotation.md). Create a fresh name and reference, switch callers, verify access and revoke the old reference and the provider credential separately.

### Follow-up fixes (2026-12-22, PR #17)

PR #17 (`fix/R0-008-broker-followups`) was open for owner review on this date. It closes finding L-b of the R0-008 re-review: a revoked secret could come back through DELETE and then INSERT.
- Migration `presence_core` 0007 revokes DELETE on `presence_core_secretreference` from `presence_app`. The row stays, and the row is what keeps the secret revoked.
- Database CHECK constraints allow only valid names, property keys and environments. `(tenant_id, path)` is unique. So a row with the property key `_tenant` cannot point at a tenant-wide secret and bring it back after it was revoked.
- `resolve()` checks the name, property key and environment again, and denies a reference that is not valid even if it is in the table.
- Consequence: the runtime role cannot delete a reference at all. Offboarding or erasure needs a separate retention role, which is not built.
- Reversing 0007 gives DELETE back to the runtime role and reopens L-b.

### Follow-up fixes (2026-12-28, PR #22)

PR #22 (`fix/R0-001-008-smoke-leak-and-broker-hardening`) further hardens the OpenBao client and broker lifecycle:
- `create()` accepts `SecretValue` directly, scrubs exception locals under both `DEBUG=False` and `DEBUG=True`, and compensates failed database commits by deleting the newly written OpenBao metadata path (`<mount>/metadata/tenants/...`) so `cas=0` retries succeed cleanly. Grant the runtime OpenBao token `delete` on `<mount>/metadata/tenants/*` in production.
- OpenBao HTTP calls block redirects, cap responses at 1 MiB, and enforce a single overall deadline across TLS handshake, headers and body.

### How to use a secret

```python
from presence_core import secret_broker

reference = secret_broker.create(
    tenant_id, name="smtp", value=value, environment="production", actor="operator:op-1", store=store
)
# keep reference.pk, never the value
secret = secret_broker.resolve(tenant_id, reference.pk, caller="service:mailer", purpose="send digest", store=store)
client.login(password=secret.reveal())  # reveal only here; never put it in a prompt, log or table
```
