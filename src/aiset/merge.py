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

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .descriptor import Node, array_item_node
from .errors import MergeError
from .jsonsrc import TemplateRef

BASE_FIRST = "base"
UPDATE_FIRST = "update"
PREFERENCES = (BASE_FIRST, UPDATE_FIRST)
ARRAY_MODES = ("replace", "both", "object")
LOAD_PREFERENCES = ("loaded", "existing")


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

    def to_dict(self) -> dict[str, Any]:
        return {"value": _copy(self.value), "provenance": _copy(self.provenance)}


def merge_import(
    loaded: Any,
    existing: Any,
    root: Node,
    *,
    load_preference: str = "loaded",
    array_mode: str = "replace",
    preserve_local_secrets: bool = True,
    can_import_secret: bool = False,
) -> ImportResult:
    """Merge import layers and apply a descriptor-aware secret boundary."""
    if load_preference not in LOAD_PREFERENCES:
        raise MergeError(
            f"load_preference must be one of {LOAD_PREFERENCES}, "
            f"got {load_preference!r}"
        )
    prefer = UPDATE_FIRST if load_preference == "loaded" else BASE_FIRST
    merged = merge(existing, loaded, prefer=prefer, array_mode=array_mode)
    provenance: dict[str, dict[str, str]] = {}
    value = _apply_import_policy(
        merged,
        loaded,
        existing,
        root,
        "",
        load_preference,
        preserve_local_secrets,
        can_import_secret,
        provenance,
    )
    return ImportResult(value=value, provenance=provenance)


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