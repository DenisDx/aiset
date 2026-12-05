# aiset-flutter compatibility update

Status: draft

## Scope and requirements

This handoff describes the semantic changes implemented in Python aiset 0.1.1
for [spec_aiset_extensions.md](spec_aiset_extensions.md). Dart names and existing
APIs may differ; preserve their compatibility. Apply a capability only where it
is relevant to aiset-flutter. This document does not claim that Dart changes
have already been implemented or that the Dart-specific work is approved.
The host remains responsible for authentication, storage and deployment.

### Source-only JSON5 operations

Provide a storage-independent way to validate and edit a JSON5 source string
against a descriptor, returning a source-preserving candidate. Preserve
comments and unaffected source, descriptor restrictions and secret
permissions; invalid edits must fail without modifying storage. Keep existing
file and remote APIs working. A trusted composition primitive merges ordered
sources with later layers preferred, resolves substitutions and validates the
combined result. Its result may contain secrets and is not a client projection.

### Tenant-aware remote documents

Where a Dart service or adapter supports the corresponding host APIs, use the
authenticated principal's tenant by default. An administrator may explicitly
select a tenant when authorized by the host. A client-supplied tenant is not
proof of authorization. Never expose another tenant's source or values.

### Layered composition and editing

Support a single composed view of user, published and private layers when the
host exposes them. Merge in that order. Ordinary users may edit the user layer;
published values are read-only to them, while authorized administrators may edit
them without bypassing independently read-only descendants. Private data is
server-side and absent from ordinary client descriptors, trees, values,
errors and events. Server keys are absent from ordinary responses even for an
administrator.

Keep separate user, published and private revisions. A published update alone
must not invalidate a user revision. The host validates a write against a
consistent current snapshot and atomically checks all captured layer revisions
when persisting exactly one layer; otherwise reject with a revision conflict or
re-read and revalidate. Reject mixed-layer batches without writing any layer.
Report a composed tree as such, never as an exact source file. Provide separate
authorized original sources and source-preserving edits. Avoid silently
replacing a stored substitution with a synthetic resolved tree value.

Python's host integration uses explicit published, private and key JSON Pointer
boundaries; it conservatively hides a dynamic container containing protected
descendants and only accepts fixed object-child published boundaries. The host
must classify all private nodes and server-generated keys, own quotas and
backups, and filter its own notifications. A Dart client must respect the
capabilities and projections it receives rather than infer privacy from values.

### Sensitive source policy

Show server-generated keys only to an authorized administrator after a clear
warning and explicit confirmation. Cancellation makes no disclosure request.
The default redacted source is explicitly read-only and must never be saved as
an original. Reject the redaction marker in key fields, including template
fallbacks and resolved values. Do not prohibit unrelated authorized edits solely
because another layer contains a key. Where decryption is unavailable, an
authorized view may display encrypted values without decrypting them.

### Opaque storage

Represent opaque source as arbitrary bytes, with byte-exact create, read and
revision-checked replacement. Do not parse or partially validate the encrypted
content; report server validation authority as `none`. The Python HTTP API
transports bytes in a base64 `source` field, requires authentication and uses
non-cacheable responses. The host owns atomic CAS, exclusive creation,
aggregate quota including backups, and envelope validation.

### Dart-specific additions from the original specification

These are requested in Part B of the original specification, not implemented
by the Python changes and not evidence of existing Flutter functionality:

- Compose an `AppConfig` with `aiui_services` mounted from the remote service
  document and the rest stored in the encrypted vault. Route edits by path.
  A branch-first, vault-second save reports partial success if the second write
  fails and supports idempotent retry. Export/import operates on the composed
  whole; export excludes secrets by default.
- Provide an encrypting storage decorator that round-trips the exact JSON5
  source, obtains the key from the host, and sends only the encrypted envelope
  to the server. Follow the envelope and cryptographic parameters in Part B;
  never send the key or plaintext to the server.
- Provide a token-supplying remote adapter with refresh/re-login hooks. Omit
  `Authorization` when no token exists; invoke the configured 401 flow once
  per session as specified.
- Use the stable top-level `aiui_services` path in `AppConfig`; its cross-project
  convention must also be documented in the aiui specification by its owner.

The original specification's Python-first rule still applies: do not infer
approval for a Dart-only core capability absent from Python from this handoff.
Resolve that scope with the product owner before implementing such a capability.
Do not treat the optional async-native Python store path as implemented: the
existing ASGI adapter uses the shared synchronous dispatcher.

## Implementation plan

- [ ] Compare these contracts with existing Dart capabilities and agree the
  applicable scope before changing public APIs.
- [ ] Implement applicable source, storage, projection and editor changes while
  preserving existing behavior.
- [ ] Coordinate host integration and the `aiui_services` convention with their
  respective owners.

## Acceptance and verification

- Existing Dart tests and integrations remain green.
- Source edits preserve unrelated JSON5 text and refuse invalid or unauthorized
  changes; composed results are never mistaken for original source.
- Different tenants remain isolated; admin target selection is authorized.
- Private paths and values, including metadata and notifications, never reach
  ordinary clients. Keys remain hidden until explicit confirmed disclosure;
  redacted source and markers cannot be persisted as real keys.
- Independent layer revisions, snapshot races and mixed-layer rejection behave
  as specified, with no partial layer write.
- Opaque random bytes round-trip exactly and are reported as unvalidated.
- If approved, Dart-specific tests cover encryption without plaintext/key
  disclosure, two-phase partial-save reporting and retry, secret-free exports,
  token omission and one re-login trigger per session.
