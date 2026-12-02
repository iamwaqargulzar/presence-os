# Secrets Management

Bring a proper secrets boundary in before public beta with real customer integrations.

Recommended: OpenBao or equivalent.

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

Code: `apps/core/presence_core/secret_broker.py`; table `presence_core_secretreference` under forced RLS; contract `contracts/schemas/secret-reference.schema.json`.

- Business tables keep a `SecretReference` (backend, path, version). They never hold the value.
- Values live in OpenBao KV version 2 (ADR-0033) at `tenants/<tenant_id>/<property or _tenant>/<environment>/<name>`. Every tenant, property and environment has its own namespace (E-022).
- `resolve()` returns a `SecretValue`. Its str, repr, format, pickling and JSON output never show the value; only `reveal()` returns it, at the point of use.
- Every create, resolve and revoke is audited with the caller and purpose. The value is never recorded.
- It fails closed:
  - another tenant's reference, a revoked reference, and a reference whose path points outside its own namespace are all denied;
  - if OpenBao is unreachable, the resolve fails;
  - error messages never include the value or OpenBao's response body.
- The database lets a reference change only once, from not revoked to revoked (trigger `secretreference_guard`); its backend, path, version and names never change.
- `create()` writes the OpenBao path with check-and-set 0, so a path is written once; two racing creates cannot both succeed.
- Rotation follows `docs/runbooks/secrets-rotation.md`: create a new reference, switch callers, then revoke the old one.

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
