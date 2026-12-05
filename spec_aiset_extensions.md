# aiset / aiset-flutter — required additions

The capabilities aiui requires the `aiset` (Python) and `aiset-flutter` libraries to
add, each described in aiset's own terms — the descriptor grammar, the configuration
document format, and the `Store`/`Service` interfaces — so the aiset team can
implement them without reading any other project's code.

One entry per capability: **what** to add, **why**, and a concrete **example** of the
descriptor, the document, or the interface. The aiui specification is background
information; aiset remains a general-purpose library for many hosts.

---

## Part A — aiset (Python)

### A-P1 — String-based source seam (no persistence in aiset)

**What.** Add document operations that take and return the JSON5 **body as a plain
string** without accessing storage. The host obtains and persists the string and
owns revision/CAS/backup/notification semantics. The existing file store and its
APIs remain supported without regression; aiset adds no database driver or
database migrations.

**Why.** The settings engine (aiset) and the durable state of record (the host's
storage) stay cleanly separated: aiset owns descriptor/merge/validation/service
semantics over a string; the host owns persistence — so the same JSON5 document can
live in a file or in PostgreSQL with no change to aiset.

**Example (interface).**
```python
# aiset: string in, string out — no storage of its own.
source = "…"                                # host: from a file, a DB, or a plain variable
candidate = service.edit(source, "/title", "…")   # aiset: pure string transform
issues = service.validate(candidate)              # aiset: descriptor validation
# the host then persists `candidate` however it likes (file / DB / variable)
```

### A-P2 — Per-principal document resolution

**What.** The service resolves one registered document id through the authenticated
principal: the same id (`shared`) maps to that principal's own document. Registration is
per id, not per principal; the principal is derived from the request scope.

**Why.** Multi-tenant hosting: many principals share one grammar and one id, each with
their own document, without registering a document per account — and without leaking
one principal's data to another.

**Example (registration).**
```python
service.register("shared", per_principal=True)
service.load("shared", principal=alice)   # alice's document
service.load("shared", principal=bob)     # bob's document — never alice's
```

### A-P3 — Layered documents and the effective merge

**What.** A registered document is the composition of layers: a client-writable
**user layer**, a server-owned **published layer** (`read_only` for the user
principal, writable for the admin principal), and a **private layer** merged only
server-side. Composition uses `aiset.merge` with `prefer="update"`; a write to a
`read_only` node is refused with `FORBIDDEN` for an ordinary user. Private nodes
are hidden from ordinary users in descriptors, trees, values, errors and events;
an administrator may access them under the sensitive-source policy below.

Revisions are two separate things:

- **User-document revision.** `user_shared` and `published` are separate documents, each
  with its own revision. A server update to `published` does **not** bump
  `user_shared`'s revision, so a client write carrying `expected_revision` = the user
  layer's revision is **not** conflicted by a published change.
- **Write-time snapshot consistency.** The write is validated against a consistent
  composed snapshot: the server captures the current `published` (and `private_config`)
  when it prepares/validates the candidate, and if a captured layer changes between
  that preparation and the commit (fixation) it must re-read and re-validate against
  the new layer, or reject with `REVISION_CONFLICT` — never commit a write that was
  validated against a stale layer.
- A batch changing more than one layer is rejected without any write. The host
  atomically checks the captured snapshot and persists the one changed layer.
- A composed tree identifies itself in the UI and may report layer origins.
  Individual layer sources are separately accessible subject to authorization
  and the sensitive-source policy; a composed tree is not an exact source file.

**Why.** Separate the user's own edits from server-published defaults, and keep
private (server-only) values out of the client's view.

**Example (descriptor).**
```json5
// Server-owned subtree: read_only for the user principal, writable for admin.
root: {
  type: "object",
  children: {
    published: {
      type: "object",
      read_only: true,                // user principal: write -> FORBIDDEN
      children: { defaults: { type: "object" } },
    },
    // private nodes are merged server-side and stripped from the client view
  },
}
```
```python
# effective view = (user + published) + private; private requires admin access
effective = merge(merge(user, published), private, prefer="update")
```

### A-P4 — Principal-specific descriptor views

**What.** One grammar yields two descriptors: for the user principal the server-owned
nodes are `read_only`; for the admin principal they are writable. No separate grammar
is maintained.

**Why.** Different read/write permissions per principal over the same schema.

**Example (interface).**
```python
user_view  = service.descriptor("shared", principal=user)    # read_only: true
admin_view = service.descriptor("shared", principal=admin)   # read_only: false
```

### A-P5 — Async-native service path (optional optimisation)

**What.** Where the host's storage is async, the service dispatch may run the store
path directly on the event loop instead of a worker thread, without changing
observable behaviour or error semantics.

**Why.** Avoid thread offload under ASGI hosts.

**Example (interface).**
```python
async def load(self, document_id: str, *, principal: Principal) -> LoadResult: ...
```

### A-P6 — Opaque-document mode

**What.** A registered document may be declared **opaque**: its bytes are not parsed
or validated by aiset. The host owns storage, revision checks, metadata, backups and
aggregate quota; aiset can enforce the host-supplied size limit. Its validation
authority is reported as `none` (never a partial check presented as full validation).

**Why.** The encrypted vault must store arbitrary (encrypted) content that has no
schema; only the envelope shape, size and the revision protocol are enforced.

**Example (registration).**
```python
service.register("vault", opaque=True)      # validation_authority == "none"
service.set("vault", encrypted_bytes, ...)  # stored byte-for-byte, never parsed
```

---

## Part B — aiset-flutter

### A-F1 — Composed configuration with a remote branch

**What.** One `AppConfig` whose `aiui_services` branch is mounted from a separate
remote document (the `aiset_service` profile), while the rest of the config lives in
another storage (the encrypted vault via `document_api`). Operations route by path:
edits under the branch path go to the service document; everything else to the vault.
An honest two-phase save (branch first, then vault) reports "partially saved" — never
success — if the second write fails, and retries idempotently. Export/import operates
over the composed whole, with secrets excluded from exports by default.

**Why.** Split the config across two storages (encrypted vault + a server-replicated
branch) while the editor still sees one composed document.

**Example (document).**
```json5
// AppConfig — composed from two storages:
{
  aiui_services: {          // mounted from the `aiset_service` remote document
    mode: "graph",
  },
  // everything else lives in the encrypted vault (document_api)
}
```

### A-F2 — Encrypting storage codec

**What.** A decorator over the vault storage that encrypts the source text on write
and decrypts on read; the key is supplied by the host through an interface and never
reaches the server. Source preservation is kept (the plaintext is the exact JSON5
source, comments preserved). The document declares server validation authority `none`.

**Why.** The vault's content must be encrypted at rest and in transit so the server
stores only an encrypted envelope and never sees the plaintext or the key.

**Example (document — what the server actually stores).**
```json5
// The only thing the server ever receives/stores: an encrypted envelope.
{
  format: "aiset_vault_v1",
  kdf:    { id: "scrypt", n: 32768, r: 8, p: 1, salt: "<base64>" },
  cipher: { id: "aes-256-gcm", nonce: "<base64>", ciphertext: "<base64>" },
}
```
**Example (registration).**
```python
service.register("vault", opaque=True)   # validation authority "none"
```

### A-F3 — Token-providing remote adapter

**What.** A remote adapter that supplies a `Bearer` token with refresh/re-login hooks
and 401 handling; the `Authorization` header is omitted when no token exists (aiset
rule). On 401 the adapter triggers the configured re-login/refresh flow instead of a
plain failure.

**Why.** Authenticate requests to the remote service document.

**Example (interface).**
```python
adapter = TokenRemoteAdapter(
    get_token=lambda: auth.token(),   # refresh/re-login hooks
    on_unauthorized=relogin,          # triggered exactly once per session on 401
)
```

### A-F4 — `aiui_services` branch placement convention

**What.** A stable, documented top-level path for the server branch inside
`AppConfig` (analogous to `plugins.<id>.settings`), recorded in the aiui spec so the
server, the client and the editor agree on it.

**Why.** Every consumer must discover the branch at the same fixed path.

**Example (document).**
```json5
{ aiui_services: { /* server branch */ } }
```

---

## Design decisions (answers to the aiset team's questions)

### D1 — Principal / owner model

- The `Principal` carries a **`tenant_id`** (the account id) plus a permission set.
  For a user request, `principal_from_scope` (async) derives both from the auth
  token: `tenant_id` = the token's account, permissions = the user's.
- The administrator is **permission-based, not a separate flag**: the host marks
  admin-ness by granting admin permissions on the principal (write on the published
  layer, read of secret/private nodes). An admin is not bound to one account, so it
  selects the target account **per operation** with an explicit `tenant_id`
  (account id) parameter — not by fixing a tenant into the admin principal's
  identity.
- `published` and `private` are **separate registered documents (layers)**, not
  paths inside one document. The host registers `user_shared`, `published` and
  `private_config`; aiset composes them by merge. Which nodes are published vs
  private is supplied by the host's policy: published nodes are `read_only` for
  the user principal; private nodes are hidden from ordinary users.

### D2 — Driver, dependencies, migrations

- aiset keeps its existing file store and adds a storage-independent string API.
  The new host integration ships no database driver, connection, database
  dependency or migration.
- The **host** chooses the storage and the driver and owns the tables and migrations —
  for aiui_services, `documents`/`document_revisions` in its own Alembic migrations.
  aiset never creates or migrates tables and needs no schema contract beyond the
  string.

### D3 — Opaque bytes, quota, envelope check

- Arbitrary bytes travel as the document's raw `source` (armored as text over HTTP,
  in the standard `source` field). The store accepts/returns bytes (or `str`) and
  never interprets them.
- The **host** enforces the per-document or per-account aggregate quota, including
  backups, as part of its atomic persistence operation.
- The envelope-shape check is **split across layers**: aiset's opaque mode validates
  nothing about the content and declares `validation authority = none`; the
  **host** applies the minimal
  envelope-shape check (format version, KDF id/params, cipher, nonce) in its own thin
  validator on top of the store. This reconciles "A-P6 forbids parsing" (aiset) with
  "the envelope must be checked" (host): they live in different layers.

### D4 — Sensitive source display

- Server-generated keys are not disclosed by default. An administrator may request
  them only after a UI warning and an explicit confirmation; cancel returns nothing.
- A redacted source is explicitly marked read-only and cannot be saved as an
  original. Writes reject `REDACTED` in key fields. Other authorized editing remains
  available where possible without storing the redacted representation.
- When decryption is unavailable, an authorized view may display encrypted values
  without decrypting them.

---

## Cross-cutting rules

- **Python-first.** A capability that is core must land in aiset (Python) first; a
  capability absent from Python aiset is out of scope for aiset-flutter unless
  expressly approved.
- **Capability reporting.** Each addition is a declared capability (e.g. an opaque
  document reports `validation authority = none`); the consumer reads the capability
  and never assumes it.
- **Versioning.** Additions are backward-compatible; the aiset version is bumped and
  the required minimum version is recorded in the consumer's dependency metadata.
- **Secrets.** Server secrets are not sent to clients to compute effective views.
  The only disclosure exception is the explicitly confirmed administrator request
  described in D4.
