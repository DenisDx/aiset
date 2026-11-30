# Outstanding Python aiset audit findings

Status: completed
Approval: User approved all scope on 2026-11-30, including the proposed decisions
for union conversion order, conditional creation, a dual `ValueError`/transport
merge error, the RFC 5646 locale profile, and library-only F4 implementation.

## Scope and requirements

This is the remaining work from the audit of `d4adb45` and its local fixes.
The A/F identifiers refer to the two handoffs: [Python notes](proposal_aiset_python_notes.md)
and [first batch](proposal_aiset_python_notes_1.md). Items already implemented are
not tasks here. The Python contracts are [SPEC.md](SPEC.md), [SPEC_.md](SPEC_.md)
and [SPEC_service.md](SPEC_service.md); a Flutter decision is not by itself
approval to change a Python interface. Keep source fidelity, revision checks and
all-or-nothing writes. No new transport, dependency or security redesign is
required to start the correctness work.

## Implementation plan and acceptance

### Execution plan

- [x] P1. Lock parser/source fidelity: recursively preserve comments, enforce
  separators consistently, and cover JSON5 trivia/CRLF round trips.
- [x] P2. Make recovery and rollback atomic, revision-aware and commit-aware;
  retain rejected bytes without rotating them and tolerate undecodable backups.
- [x] P3. Unify mutation authorization, authorized read projection, composed
  descriptor revisions, Config binding lifecycle and linear unique-item checks.
- [x] P4. Unify governed-key/default handling and compound template resolution;
  implement the approved union conversion order.
- [x] P5. Implement conditional creation and dual-compatible merge errors.
- [x] P6. Implement the approved locale profile and stable localized keys.
- [x] P7. Implement F4 array modes and a separate descriptor-aware, secret-safe
  import pass without modifying host applications.
- [x] P8. Run the project gate, update public/architecture/test documentation,
  approved specification overlays and the implementation record.

### 1. Prevent loss of source and recovery data (highest priority)

- [x] **Nested edits and JSON5 separators** — [jsonsrc.py](src/aiset/jsonsrc.py).
  Two distinct defects: replacing `/o` in `{o:{p:{a:1, /* keep */ b:2}}}` with
  `{p:{a:3,b:2}}` silently drops `/* keep */`; the result is still parseable.
  `_chunk_with_old_comments` reconstructs the immediate member, not the
  commented subtree. Preserve comments recursively or refuse the edit with
  `COMMENT_PRESERVATION_CONFLICT`; compare comment **ownership and bytes**, not
  just the resulting value. Separately, the object/array parser accepts
  `[1 2]` and `{a:1 b:2}`, but rejects `{a : 1}` and `{a:1 /*c*/, b:2}`.
  Implement one separator/trivia rule for both containers. Test missing commas
  as positioned errors, legal trivia on both sides of delimiters, and edit
  round trips with inline, multiline and CRLF source. Document the consequence
  for previously accepted files with missing separators.
- [x] **Recovery and rollback (A43, A44)** — [service.py](src/aiset/service.py)
  `_load_state`, `_newest_valid_backup`, `_preserve_rejected`;
  [store.py](src/aiset/store.py) `restore_backup`. Recovery uses a normal write
  that can rotate the rejected bytes into `.back`. Rollback consumes the backup
  before writing; both paths can ignore an unsuccessful commit report. The
  restored CST can also be paired with the rejected revision and an empty
  effective snapshot. Under one lock, recheck the bytes being recovered,
  preserve the rejected copy, validate the chosen backup, and confirm the
  replacement before consuming it or publishing success. Do not rotate
  rejected bytes. Treat invalid UTF-8 as invalid input, skip undecodable backup
  slots, and let explicit LKG work independently of reading the primary.
  **Accept:** cold load vs reread, invalid primary + bad newest + good older
  backup, all slots invalid, concurrent external edit, and injected write
  failure. Check disk, backup order, conflict copy, revision and next edit;
  no raw decoder exception, false success, or loss of the last good copy.

### 2. Make service operations, snapshots and revisions agree

- [x] **One edit policy (A38, A48–A50)** — [service.py](src/aiset/service.py)
  `_prepare`, `_apply_to_candidate`, `_check_operation`; [tree.py](src/aiset/tree.py)
  `_capabilities`. Single writes, batches and UI flags currently make separate
  decisions. Use the actual before/after candidate and decoded pointer tokens;
  check created, replaced **and removed** descendants, fixed values, permissions
  and unsupported hooks on every operation. Do not parse the entire source
  separately for authorization and mutation of the same step. Keep the final
  validation and locked revision check. Test direct vs staged writes, dry-run
  vs commit, escaped keys, array append under a restricted-key object, and an
  operation following an earlier create. Rejected batches must write nothing.
  Compare the tree flags with a representative valid action at each row: a
  fully populated closed object or union must not offer an impossible add, a
  fixed array container is not a removable item, and an absent read-only field
  differs from an already initialized one. Preserve supported union-shape edits.
- [x] **One authorized read projection (A40, A41, A47)** —
  [service.py](src/aiset/service.py), [descriptor.py](src/aiset/descriptor.py),
  [tree.py](src/aiset/tree.py). Apply the same principal-aware decision to
  `load`/LKG, existing and absent/defaulted `get`, authorized descriptor and
  tree metadata, and subscription delivery. A denied row must not carry
  value-bearing metadata through a parent description, alternative, comment,
  template fallback or provenance. For subscriptions filter the **whole**
  delivered path list, including mixed or ancestor subscriptions. Check that
  permitted siblings and trusted host callbacks still work. Do not duplicate
  the historical [improvement proposal](proposal_improvement8.md).
- [x] **Revision of a composed descriptor** — `compile_descriptor` in
  [descriptor.py](src/aiset/descriptor.py) hashes only the main source.
  Changing a mounted fragment's field from `int` to `string` produced a
  different compiled tree with the same revision. Include ordered typedef
  sources, fragment contents and mount locations in an unambiguous digest;
  retain the single-source token when no extras exist. Check determinism and
  rejection of a write staged against the previous composition.
- [x] **Mounted/bound `Config` lifecycle** — [config_obj.py](src/aiset/config_obj.py).
  `Config.load(..., mount="plugin")` returns a mounted view; `reload()` on
  unchanged bytes returns the unmounted source. `update()` also constructs a
  new object without the original service binding, and `save()`'s default root
  pointer is refused by `Service.set`. Define the editable-base vs derived-view
  lifecycle against service spec §15 before changing persistence. Test an
  unchanged mounted reload and a bound load/update/save or explicit read-only
  refusal; never write a merged layer back as a reserialized document.
- [x] **Large-array validation** — `_validate_array` in
  [validator.py](src/aiset/validator.py) compares every element with a
  newly sliced suffix for `unique_items`. A valid list of distinct values is
  the worst case, well below the advertised 100,000-item limit. Replace the
  quadratic scan with indexed structural equality, keeping the original issue
  path and Python service semantics (`true` differs from `1`; object key
  order is irrelevant). This equality is **not** F4 import identity. Compare
  old/new diagnostics and measure scaling as the size of a distinct list doubles.

### 3. Resolve templates and defaults consistently

- [x] **Compound and malformed references (A22, A23)** —
  `Resolver.resolve_text` in [resolver.py](src/aiset/resolver.py). Record every
  contributing name and the highest-precedence source, never values; keep the
  single-variable response compatible. Skip a whole nested reference instead
  of partially substituting it. Test repeated/adjacent names from different
  layers, `${A:-${B}}` with `A` set and unset, and a valid reference following
  it. Environment-supplied text must not be rescanned.
- [x] **Governed keys and union selection (A25, A26)** —
  [descriptor.py](src/aiset/descriptor.py), [resolver.py](src/aiset/resolver.py),
  [validator.py](src/aiset/validator.py). Unify fixed/dynamic key selection,
  including `key_enum` and the meaning of `key_pattern` (`match` vs `search`
  currently differs). Forbidden keys must get neither defaults nor
  substitutions. For ambiguous union members, the notes request trying
  conversions in declaration order and keeping the first successful result.
  **Decision:** correction 7 currently selects by stored shape, first declared
  for an untyped placeholder. Approve an amendment before changing it. Compare
  quoted and bare numeric/text references, failure of every alternative, and
  absence of diagnostics/provenance from discarded alternatives. Validation of
  the complete alternative remains authoritative.

### 4. Explicit API and interoperability decisions

- [x] **Conditional creation (A45)** — [httpd.py](src/aiset/httpd.py),
  [store.py](src/aiset/store.py). Distinguish an absent registered document
  (404) from unreadable storage (500/503) and invalid existing bytes. Propose a
  permissioned, validated create-if-absent operation with an atomic
  precondition; do not reinterpret a missing write revision. Two simultaneous
  creates must yield one success and one conflict, and no existing bytes may
  be replaced. Until approved, seed out of band, not on a generic load error.
- [x] **Python merge exception (A37)** — [merge.py](src/aiset/merge.py).
  Service spec §14 explicitly promises `ValueError` to Python callers; HTTP
  already uses `BAD_REQUEST`. Decide on a compatible exception catchable both
  ways, or approve a breaking change. Test Python `merge`, `Config.update`
  and HTTP before changing the contract.
- [x] **Locale negotiation and stable translation keys (F2, F3)** —
  [descriptor.py](src/aiset/descriptor.py), [tree editor](src/aiset/assets/aiset-tree.js).
  Replace permissive subtag matching and exact-only lookup with a documented
  RFC 5646 profile and RFC 4647 truncation; settle reserved four-letter
  primaries explicitly (the handoff requests 2–3 or 5–8). Test scripts,
  regions, variants, extensions, private use and `ru-RU` → `ru`. Allow the
  host to pass the locale through editor reloads. Propose optional nonempty,
  shareable, path-independent `key` on the localized wrapper: active-locale
  translator by key → active inline text → default-language translator by key
  → default inline text. No second translation. Preserve literal-string lookup
  and default-string legacy exports, reject other wrapper keys, never
  translate comments. Confirm host override precedence for Python and test
  both `title` and `description`.
- [x] **Array merge and import (F4)** — [merge.py](src/aiset/merge.py) and the
  host import boundary. Keep `array_mode="replace"` and
  `preserve_local_secrets=false` as defaults. Propose `both` (stable base-first
  union, update-only entries appended, `prefer` chooses the duplicate's
  representation) and `object` (same union for objects, non-objects only from
  the update). Use structural object identity, order-independent membership of
  nested arrays, opaque templates, and canonical scalar keys: `true`, `1`,
  `1.0`, `"1"` coincide; `"1.0"` does not; null only equals null. Keep the
  descriptor-aware preservation pass **separate** from the pure merge. Define
  `load_preference=loaded|existing` and element provenance before import;
  preserve existing local secrets, allow authorized import-only ones, and
  never return them in diagnostics. Verify exact order, representation,
  rejected flags and nested-array preservation against shared fixtures from
  the [full F4 design](proposal_aiset_python_notes.md#f4--element-wise-array-merge-modes--a-secret-preserving-import-pass).

## Verification gate

Each item needs a regression on its public surface, not just its helper.
Run [the project gate](test.sh); check persisted bytes and service results for
write/recovery changes. For wire/grammar changes, agree on fixtures with the
Flutter implementation before updating either compatibility baseline. This
proposal does not claim that cross-implementation verification has been run.

## Verification result

- `./test.sh`: 588 tests passed; all descriptor diagnostics passed; tracked
  examples remained unchanged.
- `pyflakes src tests demo2` and `git diff --check` passed.
- Host applications were not modified.
- Cross-implementation Flutter fixture verification was not run; approved
  grammar/API fixtures are implemented and covered on the Python side.
