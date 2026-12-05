# aiset

Shared, encapsulated JSON5 settings library for aidir, aibt, sndbx, colloc,
and other projects.

- Reads, validates, and edits JSON5 configuration while preserving comments and
  untouched source bytes.
- Resolves `${VAR}` / `${VAR:-default}` templates with one global policy and
  never persists resolved secrets.
- Describes project fields with a shared descriptor and a JSON Pointer edit
  contract, including localized `description`/`title` text resolved per locale
  in tree snapshots.
- Ignores project-owned descriptor metadata at runtime and reports it through
  development validation.
- Exposes one service over Python, HTTP, and MCP-shaped envelopes, with
  reusable UI assets for embedding into any host settings page.
- Ships its own backend, frontend, and a standalone demo on default port
  **8383** with no host, accounts, Redis, or model.

The complete design is [SPEC.md](SPEC.md); the normative service and transport
interface is [SPEC_service.md](SPEC_service.md). The interface is versioned:
incompatible versions fail with a clear compatibility error.

## Status

Milestone M1 is implemented and tested: the shared core (source-preserving JSON5
template engine, descriptor compiler, resolver, validator, store, service) and
the standalone demo editor. See [IMPLEMENTATION_LOG.md](IMPLEMENTATION_LOG.md)
for the plan and for what belongs to later milestones.

Phase 4 editing capabilities are implemented as well, driven by the `demo2`
acceptance host: generated tree editors, atomic staged batches, deletion, array
append/remove, and reordering.

Not implemented yet, by specification: the MCP adapter and the lifecycle-hook
dispatcher (M2). A descriptor that binds hooks is accepted by the descriptor
compiler, but any change touching a hook-bound node is refused with
`UNSUPPORTED_CAPABILITY` rather than silently ignored.

## Quick start

Everything runs from a local virtual environment inside this directory. The
system Python is not used, and the library never creates or switches an
environment itself.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m pytest              # see ./test.sh for the current count
.venv/bin/python demo_app.py            # http://127.0.0.1:8383
```

`demo_app.py` binds `0.0.0.0` by default, serves the bundled UI and API, and
seeds `.local/demo/config.json5` and `.local/demo/aiset.json5` from
[examples/](examples/) only when those files are absent. Port and host can be
overridden with the `--<dotted.path>:<value>` convention:

```sh
.venv/bin/python demo_app.py --aiset.port:12345 --aiset.host:"127.0.0.1"
```

Descriptor diagnostics run without starting anything:

```sh
.venv/bin/aiset validate-descriptor examples/descriptor.json5
.venv/bin/aiset validate-descriptor examples/descriptor.json5 --strict --format text
```

## Using the library

```python
from aiset import merge
from aiset.resolver import Resolver
from aiset.service import Principal, Service

service = Service()
service.register(
    "main",
    "config.json5",
    open("examples/descriptor.json5").read(),
    resolver=Resolver(dotenv={"REDIS_HOST": "cache.internal"}),
)
principal = Principal.demo()          # hosts supply their own authorization

loaded = service.load("main", principal=principal)
value = service.get("main", "/log_level", principal=principal)
check = service.validate("main", "/log_level", '"critical"',
                         expected_revision=loaded.revision,
                         expected_descriptor_revision=loaded.descriptor_revision,
                         principal=principal)
result = service.set("main", "/log_level", '"critical"',
                     expected_revision=loaded.revision,
                     expected_descriptor_revision=loaded.descriptor_revision,
                     principal=principal)
assert result.stored and result.application_state == "applied"
merged = merge({"a": {"b": 1}}, {"a": {"c": 2}})
```

For a host that owns persistence, `SourceService` validates and edits JSON5
strings without reading or writing a file:

```python
from aiset.service import Principal, SourceService

source_service = SourceService(open("examples/descriptor.json5").read())
candidate = source_service.edit(source, "/log_level", '"critical"',
                                principal=Principal.demo())
issues = source_service.validate(candidate, principal=Principal.demo())
```

The host owns storage, revisions, concurrency, backups and notifications for
these source-only operations. `edit` raises on invalid or forbidden changes.
For trusted server-side processing, `compose([user, published, private])`
merges ordered JSON5 sources with later layers taking precedence, then resolves
and validates the combined value. Its result can contain private values and
must not be sent directly to clients. This primitive does not provide
principal-specific views or snapshot-consistent persistence. `edit_layer` can
prepare a source-preserving edit to one layer and validate the combined result;
the trusted host must authorize the layer and its paths and atomically compare
all captured layer revisions before saving it. It is not a client-facing layer
API; its returned source is not filtered for disclosure. It does not provide
private-data filtering or administrator overrides.

For byte-exact opaque documents, `HostedService` accepts a host-provided
`HostStore`. Register a document with `opaque=True`, `max_bytes`, and optionally
`per_principal=True`; `create`, `load`, and `set` exchange bytes and opaque
revisions. `capabilities` reports `validation_authority: "none"`. The store
must enforce exclusive creation, atomic compare-and-swap and any aggregate
quota, including backups. For tenant-scoped documents, the host supplies
`Principal.tenant_id`; `settings_admin` permits selecting another tenant
explicitly. This API currently supports opaque documents only.
Pass it as `hosted_service` to `create_app` or `create_asgi_app` to enable the
opaque HTTP routes. A host principal resolver is mandatory; the JSON `source`
field contains base64-encoded bytes. See [SPEC_service.md](SPEC_service.md)
for routes and error semantics.

For JSON5 layers, `LayeredService` accepts a host-provided `LayerStore` and a
`SourceService`. Register explicit published, private and server-key JSON
Pointer boundaries. The host supplies consistent snapshots and atomically
checks all three revisions when replacing one layer. The service provides
tenant-specific descriptor, effective and tree projections, source access and
single-layer edits. Pass it as `layered_service` to either HTTP adapter with an
authenticated principal resolver. The browser editor opts in with
`layered: true` and, for an administrator, an explicit `tenantId`.

The tree is a composed view, not an original file. Edit templates in the
individual layer source; synthetic template-derived tree values are read-only.
Private nodes are hidden from ordinary users. Server keys require an explicit
administrator confirmation; the redacted source is read-only. The host must
classify every private and server-generated key, enforce quotas and backups,
and filter any notifications it generates. See
[SPEC_service.md](SPEC_service.md) for limitations and contracts.

For layer imports, arrays are still replaced by default. Opt into the stable
element union with `array_mode="both"` or `array_mode="object"`:

```python
merge([{"id": 1}, 2], [{"id": "1"}, 3], array_mode="both")
merge_import(loaded, existing, descriptor.root,
             preserve_local_secrets=True, can_import_secret=False,
             unknown_nodes="drop", fill_missing={"/mode": '"safe"'})
```

`merge_import` is a separate descriptor-aware pass: it preserves existing local
secrets by default and reports provenance, without exposing secret values in
diagnostics. `unknown_nodes` accepts `reject` (the compatible default), `drop`
or `keep`; `fill_missing` accepts JSON Pointer to JSON5-text mappings and, when
supplied, materializes remaining descriptor defaults explicitly. Reports list
only pointers. Invalid options remain catchable as `ValueError` while also
carrying the transport error code `BAD_REQUEST`.

Whole-document service imports provide a non-writing review followed by a
policy-bound confirmation:

```python
review = service.review_import(
    "main", source, expected_revision=loaded.revision,
    expected_descriptor_revision=loaded.descriptor_revision,
    principal=principal, unknown_nodes="drop",
    fill_missing={"/server/port": "8383"},
)
service.import_document(
    "main", source, expected_revision=loaded.revision,
    expected_descriptor_revision=loaded.descriptor_revision,
    principal=principal, unknown_nodes="drop",
    fill_missing={"/server/port": "8383"},
    review_digest=review.policy_digest,
)
```

The HTTP equivalents are `/document/import/review` and
`/document/import/confirm`. Confirmation retains the incoming source's
comments and formatting and performs the normal all-or-nothing commit.

The HTTP adapter is a dependency-free WSGI application, so a host can mount it
inside its own authenticated server, and the demo serves the same app:

```python
from aiset.httpd import create_app

app = create_app(service, base="/api/settings")
```

A host whose server is already async uses the ASGI adapter instead. It shares
the dispatcher with the WSGI one, so the two cannot drift, and
`principal_from_scope` lets an asynchronous session check hand over a finished
`Principal`:

```python
from aiset.asgi import create_asgi_app

app = create_asgi_app(service, base="/api/settings", principal_from_scope=resolve_session)
```

The bundled browser assets are served at `{base}/assets/<name>` and at
`/assets/<name>`, with or without a `static_dir`, so a host that mounts only the
API still gets the editor.

## Generated tree editor

The shipped assets add a generated editor for a whole document. The host
integration is two lines:

```python
from aiset.assets import render_tree_editor
page = render_tree_editor("demo2")
```

```js
aiset.mountTree("#settings-tree", { document: "demo2", apiBase: "/api/settings" });
```

It renders object keys and array indexes as collapsible nodes with type,
description, origin and apply policy, offers controls per type, stages every
change until **Apply**, and commits the whole batch through the atomic
operations endpoint. `getPendingOperations`, `stageOperations`,
`validatePending`, `applyPending`, `reload`, `revert`, `expandAll`,
`collapseAll`, `setValuesAsText` and `getValuesAsText` are available per
mounted instance.

A sticky search box above the tree finds keys, scalar values and descriptions;
clicking a result expands the whole path, scrolls to the row and focuses it.
`search`, `focusSearch` and `revealPath` are available programmatically, and the
line at the bottom of the same sticky strip shows the path to the topmost
visible row (`getContextPath`, plus a `contextchange` event).

Pass `locale` to `mountTree` (and through Python `service.tree`/`service.get`);
reload requests retain it. Localized wrappers may add a nonempty shared `key`
for a host translator. Language lookup uses RFC 4647 truncation, such as
`ru-RU` to `ru`; four-letter primary language subtags are rejected.

Objects and arrays are edited through their children; with `valuesAsText` (or
`setValuesAsText(true)`) every composite node additionally shows its stored
source fragment as a read-only text block, and with `showAbsent` (or
`setShowAbsent(true)`) the tree also lists the keys the descriptor allows but
the file does not contain yet. Structural actions are square icon buttons whose
purpose is in their tooltip; a nullable field carries a `null` switch that locks
the text control while the value is an explicit null, a node with a declared
default carries a small button that restores it, and the node name explains
itself on hover with the comments of the file, the description, the default, the
flags and the stored value. Every node can also be switched to raw source
editing, and a node whose value is a `${VAR:-default}` placeholder edits the
variable name and the inline fallback separately, so a substitution is never
lost by changing the value it falls back to. Interface: SPEC_service.md sections 19-21.

## Structural operations

One batch of `set`, `add`, `remove` and `move` operations is applied to a single
in-memory candidate and committed as one durable write:

```python
result = service.apply_operations(
    "demo2",
    [
        {"op": "set", "path": "/server/port", "value_text": "8384"},
        {"op": "add", "path": "/fixtures/tags/-", "value_text": '"new"'},
        {"op": "remove", "path": "/fixtures/tags/1"},
    ],
    expected_revision=loaded.revision,
    expected_descriptor_revision=descriptor_revision,
    principal=principal,
)
```

A staged batch is not a transaction system: there is no partial commit, and a
failing operation writes nothing. HTTP: `POST /api/settings/operations` and
`POST /api/settings/operations/validate`; the tree snapshot is
`GET /api/settings/tree`.

An allowlisted file may be seeded explicitly with
`POST /api/settings/document/create`. The request supplies the complete
`source` and current `expected_descriptor_revision`; an existing file returns
`409` and is never replaced. A normal load of an absent registered file remains
`404`.

## Bound Config views

`Config.load(..., mount="plugin")` keeps `editable_data` as the original
document and exposes the mounted layer through `data`. `reload()` rebuilds that
view, and `update()` retains the service binding. Persistence is intentionally
explicit: `save(pointer=..., value_text=...)` writes through `service.set`.
Derived or merged `data` is never reserialized over the document root.

## Repository layout

```text
aiset/
  pyproject.toml            package metadata, console script, no runtime deps
  demo_app.py               standalone entry point (plain HTTP, port 8383)
  src/aiset/
    errors.py               stable error codes and HTTP status mapping
    pointer.py              JSON Pointer parsing and traversal
    jsonsrc.py              source-preserving JSON5 template engine (parse/edit)
    descriptor.py           descriptor load, validate, compose, compile
    validator.py            value validation and operational limits
    resolver.py             environment resolution and effective snapshots
    store.py                revisions, lock, atomic write, backups, LKG
    service.py              the shared read/validate/set pipeline
    config_obj.py           Config object model and mount grammar
    merge.py                pure merge(base, update)
    httpd.py                WSGI HTTP adapter and the shared dispatcher
    asgi.py                 ASGI adapter for async hosts
    cli.py                  `aiset validate-descriptor`, `aiset validate-document`
    assets/                 reusable UI assets (JS + CSS)
  frontend/index.html       demo page using the shipped assets
  examples/                 demo and aiset descriptors/configurations, editing skill
  tests/                    library and host automated suite
  demo2/                    complete acceptance host (backend, frontend, descriptor, tests)
  run_demo2.sh              supported demo2 entry point
  .local/demo/              editable demo state (seeded, never tracked)
```

## Integration boundary

Host projects use aiset unchanged, supplying paths, descriptors, configuration,
and public API hooks. Host-specific adapters remain outside this directory.
Placement: aidir keeps `aiset/` at the project root; other projects use
`src/aiset/` when a `src/` directory exists, otherwise `aiset/` at the root.

Python environments: normal embedded operation installs aiset into the host
project's venv. Standalone development, tests, and the demo use the local
`.venv/` inside this directory. Both environments install the same package; the
library never activates, creates, or repairs an environment.

## Environment resolver policy

One resolver policy for every host, highest priority first:

1. explicit host overrides;
2. the process environment;
3. a supplied `.env` mapping;
4. the placeholder's inline default;
5. the descriptor/config `default`.

A value from `.env` wins over the config `default`. `:-` uses POSIX shell
semantics and is the only supported operator: `${VAR}` yields the empty string
when the variable is unset or empty, `${VAR:-default}` yields `default` then.
Resolution is single-pass, environment values are data, and `env.allowed` gates
resolution. The browser never receives environment values; server validation is
authoritative.

Numeric environment conversions use ASCII decimal digits: `int` accepts an
optional sign; `number` also accepts a fraction and an exponent. Underscore
separators and non-ASCII digits result in an `env_conversion` issue.

Hosts that currently behave differently are brought into line during
integration: aidir substitutes before parsing and adopts source-preserving
editing; aibt consults `.env` before the process environment and reverses it;
sndbx already matches the order but adopts the same `:-` semantics; colloc
introduces a JSON5 file through its migration adapter. No host-specific
precedence profile exists in the library.

## Documents

| File | Responsibility |
|---|---|
| [DOCUMENTS.md](DOCUMENTS.md) | Document map for the whole project. |
| [SPEC.md](SPEC.md) | Complete specification (read-only for agents). |
| [SPEC_service.md](SPEC_service.md) | Normative Python/HTTP/MCP interface. |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Internal file structure, logical components, and data flows. |
| [IMPLEMENTATION_LOG.md](IMPLEMENTATION_LOG.md) | Implementation plan and work log. |
| [ROADMAP.md](ROADMAP.md) | Deferred work and directions that are not current assignments. |
| [proposal_demo2.md](proposal_demo2.md) | Proposal for the `demo2` acceptance host and the reusable editor extensions it required. |
| [SPEC_.md](SPEC_.md) | Approved amendments to the protected `SPEC.md` (structural operations, tree snapshots, generated editors). |
| [AGENT_INTEGRATION.md](AGENT_INTEGRATION.md) | Integration guide for agents: steps, invariants, design rationale and pitfalls. |
| [TEST.md](TEST.md) | Test protocol and acceptance mapping. |
| [commands.md](commands.md) | Setup, run, and test commands. |
| [AGENTS.md](AGENTS.md) | Agent workflow (read-only for agents). |
| [memory/context.md](memory/context.md), [memory/history.md](memory/history.md) | Agent working context and change log. |

[AGENTS.md](AGENTS.md) is read-only. Corrections to protected documents use a
`<name>_.md` proposal, except `SPEC.md`, whose approved amendments live in
`SPEC_.md`. Local overrides and working notes use the `local_` prefix and are
excluded from Git.