"""Pure configuration merge (SPEC.md section 10.1, SPEC_.md correction 5).

Two precedence modes share one recursive walk:

- `prefer="base"` (the default): the base decides every conflict. Objects merge
  recursively; scalars, arrays, null and type mismatches keep the base value.
  Fields only in the update are added, fields only in the base are kept.
- `prefer="update"`: the historical behaviour, where the update replaces the
  base on any conflict.

Inputs are never mutated and an update cannot delete a base field in either
mode.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .descriptor import Node, array_item_node, node_at
from .errors import AisetError, Forbidden, MergeError, SecretAccessDenied
from .jsonsrc import TemplateRef, parse_fragment
from .pointer import format_pointer, parse_pointer

BASE_FIRST = "base"
UPDATE_FIRST = "update"
PREFERENCES = (BASE_FIRST, UPDATE_FIRST)
ARRAY_MODES = ("replace", "both", "object")
LOAD_PREFERENCES = ("loaded", "existing")
UNKNOWN_NODE_POLICIES = ("reject", "drop", "keep")


def merge(
    base: Any,
    update: Any,
    *,
    prefer: str = BASE_FIRST,
    array_mode: str = "replace",
) -> Any:
    """Merge `update` onto `base`; inputs are not mutated.

    `prefer` selects who wins a conflict. With the default `"base"` the base
    value survives every non-object conflict; `"update"` restores the original
    rule where the update replaces the base.
    """
    if prefer not in PREFERENCES:
        raise MergeError(f"prefer must be one of {PREFERENCES}, got {prefer!r}")
    if array_mode not in ARRAY_MODES:
        raise MergeError(
            f"array_mode must be one of {ARRAY_MODES}, got {array_mode!r}"
        )
    return _merge(base, update, prefer, array_mode)


def _merge(base: Any, update: Any, prefer: str, array_mode: str) -> Any:
    if isinstance(base, dict) and isinstance(update, dict):
        merged = {
            key: (
                _merge(value, update[key], prefer, array_mode)
                if key in update
                else _copy(value)
            )
            for key, value in base.items()
        }
        for key, value in update.items():
            if key not in base:
                merged[key] = _copy(value)
        return merged
    if isinstance(base, list) and isinstance(update, list) and array_mode != "replace":
        return _merge_arrays(base, update, prefer, array_mode)
    return _copy(base if prefer == BASE_FIRST else update)


def _merge_arrays(
    base: list[Any], update: list[Any], prefer: str, array_mode: str
) -> list[Any]:
    """Stable element union, with update-only entries appended."""
    update_by_key: dict[Any, Any] = {}
    for item in update:
        update_by_key.setdefault(_identity(item), item)
    out: list[Any] = []
    seen: set[Any] = set()
    if array_mode == "both":
        first = base
    elif array_mode == "object":
        first = [item for item in base if isinstance(item, dict)]
    else:  # pragma: no cover - validated by merge()
        first = []
    for item in first:
        key = _identity(item)
        if key in seen:
            continue
        winner = item if prefer == BASE_FIRST else update_by_key.get(key, item)
        out.append(_copy(winner))
        seen.add(key)
    for item in update:
        key = _identity(item)
        if key in seen:
            continue
        out.append(_copy(item))
        seen.add(key)
    return out


def _copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy(item) for item in value]
    return value


@dataclass(frozen=True)
class ImportResult:
    """Pure imported value and element provenance, with no secret diagnostics."""

    value: Any
    provenance: dict[str, dict[str, str]]
    dropped_undeclared: tuple[str, ...] = ()
    kept_undeclared: tuple[str, ...] = ()
    filled_from_host: tuple[str, ...] = ()
    filled_from_default: tuple[str, ...] = ()
    policy_digest: str = ""
    report_policies: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a detached wire-safe result."""
        out = {
            "value": _copy(self.value),
            "provenance": _copy(self.provenance),
        }
        if self.report_policies:
            out.update(
                {
                    "dropped_undeclared": list(self.dropped_undeclared),
                    "kept_undeclared": list(self.kept_undeclared),
                    "filled_from_host": list(self.filled_from_host),
                    "filled_from_default": list(self.filled_from_default),
                    "policy_digest": self.policy_digest,
                }
            )
        return out


def merge_import(
    loaded: Any,
    existing: Any,
    root: Node,
    *,
    load_preference: str = "loaded",
    array_mode: str = "replace",
    preserve_local_secrets: bool = True,
    can_import_secret: bool = False,
    unknown_nodes: str = "reject",
    fill_missing: dict[str, str] | None = None,
) -> ImportResult:
    """Merge import layers and apply optional descriptor-aware import policies."""
    if load_preference not in LOAD_PREFERENCES:
        raise MergeError(
            f"load_preference must be one of {LOAD_PREFERENCES}, "
            f"got {load_preference!r}"
        )
    if unknown_nodes not in UNKNOWN_NODE_POLICIES:
        raise MergeError(
            f"unknown_nodes must be one of {UNKNOWN_NODE_POLICIES}, "
            f"got {unknown_nodes!r}"
        )
    if fill_missing is not None and not isinstance(fill_missing, dict):
        raise MergeError("fill_missing must be a mapping or None")
    if fill_missing is not None and not all(
        isinstance(pointer, str) and isinstance(value_text, str)
        for pointer, value_text in fill_missing.items()
    ):
        raise MergeError("fill_missing must map string JSON Pointers to string values")

    imported_loaded = _copy(loaded)
    imported_existing = _copy(existing)
    dropped: set[str] = set()
    if unknown_nodes == "drop":
        imported_loaded = _drop_undeclared(
            imported_loaded, root, "", dropped, protect_stored=False
        )
        imported_existing = _drop_undeclared(
            imported_existing,
            root,
            "",
            dropped,
            protect_stored=True,
            can_import_secret=can_import_secret,
        )

    filled_host: list[str] = []
    filled_default: list[str] = []
    if fill_missing is not None:
        imported_loaded = _fill_missing(
            imported_loaded,
            root,
            fill_missing,
            can_import_secret=can_import_secret,
            filled_host=filled_host,
            filled_default=filled_default,
        )

    prefer = UPDATE_FIRST if load_preference == "loaded" else BASE_FIRST
    merged = merge(imported_existing, imported_loaded, prefer=prefer, array_mode=array_mode)
    provenance: dict[str, dict[str, str]] = {}
    value = _apply_import_policy(
        merged,
        imported_loaded,
        imported_existing,
        root,
        "",
        load_preference,
        preserve_local_secrets,
        can_import_secret,
        provenance,
    )
    kept: set[str] = set()
    if unknown_nodes == "keep":
        kept.update(_undeclared_paths(value, root))
    return ImportResult(
        value=value,
        provenance=provenance,
        dropped_undeclared=tuple(sorted(dropped)),
        kept_undeclared=tuple(sorted(kept)),
        filled_from_host=tuple(sorted(filled_host)),
        filled_from_default=tuple(sorted(filled_default)),
        policy_digest=_policy_digest(unknown_nodes, fill_missing),
        report_policies=unknown_nodes != "reject" or fill_missing is not None,
    )


def _policy_digest(unknown_nodes: str, fill_missing: dict[str, str] | None) -> str:
    """Bind a reviewed import to its unknown-node and fill policies."""
    policy = {
        "unknown_nodes": unknown_nodes,
        "fill_missing": fill_missing,
    }
    payload = json.dumps(
        policy, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _drop_undeclared(
    value: Any,
    node: Node | None,
    path: str,
    dropped: set[str],
    *,
    protect_stored: bool,
    can_import_secret: bool = False,
) -> Any:
    """Copy a layer without undeclared nodes, guarding stored protected parents."""
    if _opaque_container(node):
        return _copy(value)
    if isinstance(value, dict):
        output: dict[str, Any] = {}
        for key, item in value.items():
            child_path = f"{path}/{_escape(key)}"
            child = _object_child(node, key)
            if child is None and not _opaque_container(node):
                if protect_stored:
                    _require_droppable(node, path, can_import_secret)
                dropped.add(child_path)
                continue
            output[key] = _drop_undeclared(
                item,
                child,
                child_path,
                dropped,
                protect_stored=protect_stored,
                can_import_secret=can_import_secret,
            )
        return output
    if isinstance(value, list):
        output = []
        for index, item in enumerate(value):
            child = array_item_node(node, index) if node is not None else None
            output.append(
                _drop_undeclared(
                    item,
                    child,
                    f"{path}/{index}",
                    dropped,
                    protect_stored=protect_stored,
                    can_import_secret=can_import_secret,
                )
            )
        return output
    return _copy(value)


def _opaque_container(node: Node | None) -> bool:
    """Return whether a node explicitly permits arbitrary JSON descendants."""
    return node is not None and node.type == "any"


def _require_droppable(
    node: Node | None, path: str, can_import_secret: bool
) -> None:
    """Reject removal of a stored unknown node from a protected position."""
    protected: list[Node] = []
    current = node
    while current is not None:
        protected.append(current)
        current = current.parent
    if any(item.read_only or item.const is not None for item in protected):
        raise Forbidden(f"Path {path!r} is protected")
    if any(item.secret for item in protected) and not can_import_secret:
        raise SecretAccessDenied(f"Path {path!r} is a secret subtree")


def _undeclared_paths(value: Any, node: Node | None, path: str = "") -> set[str]:
    """List the outermost undeclared pointers in one candidate."""
    if _opaque_container(node):
        return set()
    if isinstance(value, dict):
        found: set[str] = set()
        for key, item in value.items():
            child_path = f"{path}/{_escape(key)}"
            child = _object_child(node, key)
            if child is None:
                found.add(child_path)
            else:
                found.update(_undeclared_paths(item, child, child_path))
        return found
    if isinstance(value, list):
        found = set()
        for index, item in enumerate(value):
            found.update(
                _undeclared_paths(
                    item,
                    array_item_node(node, index) if node is not None else None,
                    f"{path}/{index}",
                )
            )
        return found
    return set()


def _fill_missing(
    loaded: Any,
    root: Node,
    fill_missing: dict[str, str],
    *,
    can_import_secret: bool,
    filled_host: list[str],
    filled_default: list[str],
) -> Any:
    """Fill absent direct children, preferring host values over defaults."""
    output = _copy(loaded)
    for pointer in fill_missing:
        tokens = parse_pointer(pointer)
        node = node_at(root, pointer)
        if node is None:
            raise MergeError(f"fill_missing path {pointer!r} is not declared")
        if not tokens:
            raise MergeError("fill_missing cannot address the root pointer")
        if _contains(output, pointer):
            raise MergeError(f"fill_missing path {pointer!r} already exists")
        parent_pointer = format_pointer(tokens[:-1])
        if not _container_at(output, parent_pointer):
            raise MergeError(
                f"fill_missing parent {parent_pointer!r} does not exist for {pointer!r}"
            )
        _require_fillable(node, pointer, can_import_secret)

    parsed: dict[str, Any] = {}
    for pointer, value_text in fill_missing.items():
        try:
            document = parse_fragment(value_text)
            parsed[pointer] = document.stored_value(document.root)
        except AisetError as exc:
            raise MergeError(
                f"fill_missing value at {pointer!r} is not valid JSON5"
            ) from exc

    original = _copy(output)
    for pointer, value in parsed.items():
        _set_direct_child(output, pointer, value)
        filled_host.append(pointer)
    _fill_declared_defaults(
        output,
        original,
        root,
        "",
        set(fill_missing),
        can_import_secret,
        filled_default,
    )
    return output


def _fill_declared_defaults(
    value: Any,
    incoming: Any,
    node: Node | None,
    path: str,
    host_paths: set[str],
    can_import_secret: bool,
    filled: list[str],
) -> None:
    """Materialize defaults at absent declared children of existing containers."""
    if isinstance(value, dict) and node is not None and node.type == "object":
        for key, child in (node.children or {}).items():
            child_path = f"{path}/{_escape(key)}"
            incoming_has = isinstance(incoming, dict) and key in incoming
            if not incoming_has and child_path not in host_paths and child.has_default:
                _require_fillable(child, child_path, can_import_secret)
                value[key] = _copy(child.default)
                filled.append(child_path)
            if incoming_has:
                child_incoming = incoming.get(key, _MISSING) if isinstance(incoming, dict) else _MISSING
                _fill_declared_defaults(
                    value[key],
                    child_incoming,
                    child,
                    child_path,
                    host_paths,
                    can_import_secret,
                    filled,
                )
    elif isinstance(value, list):
        source = incoming if isinstance(incoming, list) else []
        for index, item in enumerate(value):
            _fill_declared_defaults(
                item,
                source[index] if index < len(source) else _MISSING,
                array_item_node(node, index) if node is not None else None,
                f"{path}/{index}",
                host_paths,
                can_import_secret,
                filled,
            )


def _require_fillable(node: Node, pointer: str, can_import_secret: bool) -> None:
    """Enforce descriptor boundaries for one created node."""
    if node.read_only or node.const is not None:
        raise Forbidden(f"Path {pointer!r} is protected from filling")
    if node.secret and not can_import_secret:
        raise SecretAccessDenied(f"Path {pointer!r} is a secret subtree")


def _contains(value: Any, pointer: str) -> bool:
    """Return whether a JSON Pointer exists in a plain value."""
    return _value_at(value, pointer) is not _MISSING


def _value_at(value: Any, pointer: str) -> Any:
    """Resolve a JSON Pointer in plain data, returning an internal sentinel."""
    current = value
    for token in parse_pointer(pointer):
        if isinstance(current, dict):
            if token not in current:
                return _MISSING
            current = current[token]
        elif isinstance(current, list):
            if not token.isdigit():
                return _MISSING
            index = int(token)
            if index >= len(current):
                return _MISSING
            current = current[index]
        else:
            return _MISSING
    return current


def _container_at(value: Any, pointer: str) -> bool:
    """Return whether a pointer addresses an object or array container."""
    found = _value_at(value, pointer)
    return isinstance(found, (dict, list))


def _set_direct_child(value: Any, pointer: str, child: Any) -> None:
    """Create one direct child at an already verified parent."""
    tokens = parse_pointer(pointer)
    parent = _value_at(value, format_pointer(tokens[:-1]))
    token = tokens[-1]
    if isinstance(parent, dict):
        parent[token] = _copy(child)
        return
    if isinstance(parent, list) and token.isdigit() and int(token) == len(parent):
        parent.append(_copy(child))
        return
    raise MergeError(f"fill_missing parent for {pointer!r} is not writable")


def _apply_import_policy(
    value: Any,
    loaded: Any,
    existing: Any,
    node: Node | None,
    path: str,
    load_preference: str,
    preserve_local_secrets: bool,
    can_import_secret: bool,
    provenance: dict[str, dict[str, str]],
) -> Any:
    if node is not None and node.secret:
        if preserve_local_secrets and existing is not _MISSING:
            provenance[path] = {"kind": "existing"}
            return _copy(existing)
        winner = load_preference
        if loaded is _MISSING:
            winner = "existing"
        elif existing is _MISSING:
            winner = "loaded"
        if winner == "existing" and existing is not _MISSING:
            provenance[path] = {"kind": "existing"}
            return _copy(existing)
        if winner == "loaded" and loaded is not _MISSING:
            if can_import_secret:
                provenance[path] = {"kind": "loaded"}
                return _copy(loaded)
        return _MISSING
    if isinstance(value, dict):
        output: dict[str, Any] = {}
        for key, item in value.items():
            child = _object_child(node, key)
            loaded_item = loaded.get(key, _MISSING) if isinstance(loaded, dict) else _MISSING
            existing_item = (
                existing.get(key, _MISSING) if isinstance(existing, dict) else _MISSING
            )
            selected = _apply_import_policy(
                item,
                loaded_item,
                existing_item,
                child,
                f"{path}/{_escape(key)}",
                load_preference,
                preserve_local_secrets,
                can_import_secret,
                provenance,
            )
            if selected is not _MISSING:
                output[key] = selected
        return output
    if isinstance(value, list):
        output = []
        for index, item in enumerate(value):
            item_node = array_item_node(node, index) if node is not None else None
            loaded_item = _matching_item(item, loaded)
            existing_item = _matching_item(item, existing)
            selected = _apply_import_policy(
                item,
                loaded_item,
                existing_item,
                item_node,
                f"{path}/{index}",
                load_preference,
                preserve_local_secrets,
                can_import_secret,
                provenance,
            )
            if selected is not _MISSING:
                output.append(selected)
        return output
    provenance[path] = {"kind": _value_source(value, loaded, existing, load_preference)}
    return _copy(value)


def _object_child(node: Node | None, key: str) -> Node | None:
    if node is None:
        return None
    if node.type == "object":
        return (node.children or {}).get(key) or node.additional_children
    if node.type == "union":
        for option in node.option_nodes or ():
            child = _object_child(option, key)
            if child is not None:
                return child
    return None


def _matching_item(value: Any, source: Any) -> Any:
    if not isinstance(source, list):
        return _MISSING
    identity = _identity(value)
    for item in source:
        if _identity(item) == identity:
            return item
    return _MISSING


def _value_source(
    value: Any, loaded: Any, existing: Any, load_preference: str
) -> str:
    loaded_matches = loaded is not _MISSING and _structurally_same(value, loaded)
    existing_matches = (
        existing is not _MISSING and _structurally_same(value, existing)
    )
    if loaded_matches and existing_matches:
        return load_preference
    if loaded_matches:
        return "loaded"
    if existing_matches:
        return "existing"
    return load_preference


def _identity(value: Any) -> Any:
    """Canonical identity for import/array union, independent of representation order."""
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("scalar", "1" if value else "0")
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return ("number", repr(value))
        decimal = Decimal(str(value)).normalize()
        text = format(decimal, "f") if decimal != 0 else "0"
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return ("scalar", text)
    if isinstance(value, str):
        stripped = value.strip()
        if value.startswith("${") and value.endswith("}"):
            return ("template", value)
        try:
            if stripped == value and "." not in value and "e" not in value.lower():
                integer = int(value)
                return ("scalar", str(integer))
        except ValueError:
            pass
        return ("string", value)
    if isinstance(value, TemplateRef):
        return ("template", value.name, value.default)
    if isinstance(value, list):
        return ("array", tuple(sorted((_identity(item) for item in value), key=repr)))
    if isinstance(value, dict):
        return (
            "object",
            tuple(sorted((str(key), _identity(item)) for key, item in value.items())),
        )
    return (type(value).__name__, repr(value))


def _structurally_same(left: Any, right: Any) -> bool:
    return _identity(left) == _identity(right)


def _escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


class _Missing:
    pass


_MISSING = _Missing()