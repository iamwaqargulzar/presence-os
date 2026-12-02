# File Ingestion Security

Pipeline:

UPLOAD → QUARANTINE → TYPE VALIDATION → SIZE/DECOMPRESSION LIMITS → MALWARE SCAN → SAFE PARSER/SANDBOX/CDR WHERE APPROPRIATE → AVAILABLE

Rules:
- store outside webroot/object storage;
- use generated object IDs;
- do not trust extension/MIME alone;
- cap archive expansion;
- isolate parsers for risky formats;
- never execute macros/scripts from user uploads;
- extracted text is untrusted data;
- access is tenant-scoped;
- preserve original when legally/operationally required;
- log ingestion status and scan version.

## Implementation (R0-008)

Code: `apps/core/presence_core/files.py`; table `presence_core_fileobject` under forced RLS; contract `contracts/schemas/file-object.schema.json`.

States: `uploaded → quarantined → type_validated → limits_checked → scanned → parsed → available`, or `rejected` with a reason (`too_large`, `unsupported_type`, `type_mismatch`, `archive_entries`, `archive_encrypted`, `archive_nested`, `archive_expansion`, `archive_corrupt`, `malware`, `hash_mismatch`, `parse_failed`). Each step is its own committed transaction and writes a `file.state` audit event. A step only moves from the state it read, so concurrent runs cannot skip one.

The database enforces the same machine (trigger `fileobject_guard`, migration `0003`), for the runtime role and the owner alike: a new row must be `uploaded` with no evidence; only the edges above, or a move to `rejected` with a reason, are allowed; `available` and `rejected` are final; the ID, tenant, hash, size, declared name and type never change; `detected_type` changes only on entering `type_validated`, `scan_version` only on entering `scanned` or `rejected`, and both must be set there. shortcut: code holding the runtime role can still walk the valid edges in order, until the pipeline worker gets its own database role.

Limits: 25 MB upload (ADR-0033); archives at most 1000 entries, 100 MB expanded and 100 times their own size, counting the bytes actually expanded, not the sizes the archive declares. Encrypted and nested archives are rejected.

Types in R0: plain text (`.txt`, `.md`, `.csv`) and zip. The type is detected from the content; the extension and declared MIME type must both agree with it.

Scanning: ClamAV daemon over TCP (`ClamdScanner`, INSTREAM). If the scanner cannot be reached, processing stops before `scanned`, the file stays unreadable, and `process()` can be run again later. Its `StreamMaxLength` must be at least 25 MB.

Storage: objects are named `<tenant_id>/<file_id>` and written once. `LocalObjectStore` is a stand-in until the Garage S3 adapter exists.

### How to ingest a file

```python
from presence_core import files

file_id = files.submit(tenant_id, name, declared_type, data, store, actor="operator:op-1")
files.process(tenant_id, file_id, store, scanner, actor="service:ingest")  # raises ScannerUnavailable: retry later
text = files.read_text(tenant_id, file_id, store)  # UntrustedText, label EXTERNAL_UNTRUSTED
```

Only `read_text` and `read_original` read a file, and both refuse anything not `available`. Anything that serves the original bytes must send `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff`.
