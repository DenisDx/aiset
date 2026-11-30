"""Environment template resolution (SPEC.md section 6).

One global policy for every host: explicit host overrides, then the process
environment, then a supplied `.env` mapping, then the placeholder's inline
default, then the descriptor/config default. `:-` uses POSIX shell semantics
and is the only supported operator. Resolution is single pass: environment
values are data and can never inject structure.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .descriptor import Node, array_item_node
from .jsonsrc import TemplateRef
from .validator import MAX_EXACT_INT, MIN_EXACT_INT, ValueIssue, type_matches

PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}")
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_INTEGER_RE = re.compile(r"[+-]?[0-9]+")
_DECIMAL_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


@dataclass
class Resolver:
    """Resolver inputs; tests inject their own mapping instead of the process env."""

    overrides: Mapping[str, str] = field(default_factory=dict)
    dotenv: Mapping[str, str] = field(default_factory=dict)
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)

    def lookup(self, name: str, inline_default: str | None) -> tuple[str, str]:
        """Return (value, source) where source is overrides/env/dotenv/default/empty."""
        for mapping, origin in (
            (self.overrides, "override"),
            (self.environ, "env"),
            (self.dotenv, "dotenv"),
        ):
            if name in mapping:
                value = mapping[name]
                if value != "":
                    return value, origin
                if inline_default is None:
                    return "", origin
        if inline_default is not None:
            return inline_default, "inline_default"
        return "", "empty"

    def presence(self, names: Iterable[str]) -> dict[str, bool]:
        """Which variables are actually set; values are never exposed."""
        out: dict[str, bool] = {}
        for name in names:
            if not _NAME_RE.fullmatch(name):
                continue
            out[name] = self.lookup(name, None)[1] in ("override", "env", "dotenv")
        return out

    def resolve_text(self, text: str, path: str, issues: list[ValueIssue],
                     provenance: dict[str, Any] | None) -> str:
        """Substitute placeholders inside a string; the result is data, not source."""
        contributors: list[dict[str, str]] = []
        resolved = self._resolve_text(text, path, issues, contributors)
        self._record_contributors(path, contributors, provenance)
        return resolved

    def _resolve_text(
        self,
        text: str,
        path: str,
        issues: list[ValueIssue],
        contributors: list[dict[str, str]],
    ) -> str:
        out: list[str] = []
        cursor = 0
        while cursor < len(text):
            start = text.find("${", cursor)
            if start < 0:
                out.append(text[cursor:])
                break
            out.append(text[cursor:start])
            reference = _template_reference(text, start)
            if reference is None:
                end = _reference_end(text, start)
                out.append(text[start:end])
                cursor = end
                continue
            end, name, default = reference
            value, origin = self.lookup(name, default)
            if origin == "inline_default":
                contributors.append({"name": name, "source": origin})
                value = self._resolve_text(default or "", path, issues, contributors)
            else:
                contributors.append({"name": name, "source": origin})
            out.append(value)
            cursor = end
        return "".join(out)

    @staticmethod
    def _record_contributors(
        path: str,
        contributors: list[dict[str, str]],
        provenance: dict[str, Any] | None,
    ) -> None:
        if provenance is None or not contributors:
            return
        if len(contributors) == 1:
            item = contributors[0]
            entry: dict[str, Any] = {"kind": "environment", "variable": item["name"]}
            if item["source"] != "env":
                entry["source"] = item["source"]
            provenance[path] = entry
            return
        order = {"override": 0, "env": 1, "dotenv": 2, "inline_default": 3, "empty": 4}
        source = min((item["source"] for item in contributors), key=order.get)
        provenance[path] = {
            "kind": "environment",
            "variables": list(contributors),
            "source": source,
        }


def resolve_value(
    value: Any,
    node: Node | None,
    resolver: Resolver,
    path: str,
    issues: list[ValueIssue],
    *,
    provenance: dict[str, Any] | None = None,
) -> Any:
    """Resolve a stored semantic tree into an effective value."""
    if isinstance(value, TemplateRef):
        return _resolve_template(value, node, resolver, path, issues, provenance)
    if isinstance(value, str):
        if "${" not in value:
            _record_file(value, path, provenance)
            return value
        if node is None or not node.env_allowed:
            _record_file(value, path, provenance)
            return value
        resolved = resolver.resolve_text(value, path, issues, provenance)
        if node.env_convert and node.env_convert != "string":
            return _convert(resolved, node, path, issues)
        return resolved
    if isinstance(value, dict) and node is not None:
        return {
            key: resolve_value(
                item,
                _object_child_node(node, key, item, resolver),
                resolver,
                f"{path}/{_escape(key)}",
                issues,
                provenance=provenance,
            )
            for key, item in value.items()
        }
    if isinstance(value, list) and node is not None:
        return [
            resolve_value(item, array_item_node(node, index), resolver,
                          f"{path}/{index}", issues, provenance=provenance)
            for index, item in enumerate(value)
        ]
    _record_file(value, path, provenance)
    return value


def _record_file(value: Any, path: str, provenance: dict[str, Any] | None) -> None:
    if provenance is not None and path:
        provenance.setdefault(path, {"kind": "file"})


def _object_child_node(
    node: Node, key: str, value: Any, resolver: Resolver | None = None
) -> Node | None:
    """Node that governs one member of an object.

    A `union` node carries its shapes in `children_options`, so an object member
    whose type is a union has to be resolved through them. The rule mirrors the
    array rule in treating selection as a resolution hint: among the
    alternatives that declare the key, the one whose declared type fits the
    stored value wins, and the first declared one is the fallback. Validation
    stays authoritative: `_validate_union` still checks the value against every
    alternative and reports a single issue when none fits.

    Without this, every `${VAR}` below such a node was reported as
    `env_not_allowed`, which made the whole document unloadable.
    """
    child = node.children.get(key) if node.children else None
    if child is not None:
        return child
    if node.option_nodes:
        candidates = [
            option.children[key]
            for option in node.option_nodes
            if option.type == "object" and key in (option.children or {})
        ]
        if not candidates:
            return None
        for candidate in candidates:
            if _accepts_resolved(candidate, value, resolver):
                return candidate
        return candidates[0]
    if node.additional_children is None:
        return None
    if node.key_enum and key not in node.key_enum:
        return None
    if node.key_pattern and re.fullmatch(node.key_pattern, key) is None:
        return None
    return node.additional_children


def _accepts_resolved(node: Node, value: Any, resolver: Resolver | None) -> bool:
    """Try one union conversion in declaration order without publishing diagnostics."""
    if resolver is None:
        return _accepts(node, _shape_of(value))
    if isinstance(value, TemplateRef):
        issues: list[ValueIssue] = []
        resolved = _resolve_template(value, node, resolver, "", issues, None)
        return not issues and type_matches(node.type, resolved)
    if isinstance(value, str) and "${" in value:
        issues = []
        resolved = resolver.resolve_text(value, "", issues, None)
        if node.env_allowed and node.env_convert:
            resolved = _convert(resolved, node, "", issues, convert=node.env_convert)
        return not issues and type_matches(node.type, resolved)
    return _accepts(node, _shape_of(value))


def _shape_of(value: Any) -> str:
    """Coarse JSON shape of a stored value, used to pick a union alternative."""
    if isinstance(value, TemplateRef):
        return "template"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "null"


def _accepts(node: Node, shape: str) -> bool:
    """True when one union alternative can carry a value of this shape.

    An unquoted placeholder carries no type yet, so it fits any alternative and
    the caller falls back to the first one that declares the key.
    """
    if shape in ("template", "null") or node.type in ("any", "union"):
        return True
    if shape in ("object", "array"):
        return node.type == shape
    return node.type == shape


def _resolve_template(
    ref: TemplateRef,
    node: Node | None,
    resolver: Resolver,
    path: str,
    issues: list[ValueIssue],
    provenance: dict[str, Any] | None,
) -> Any:
    if node is None or not node.env_allowed:
        issues.append(
            ValueIssue(path, "env_not_allowed",
                       "Unquoted placeholder requires env.allowed on the descriptor node")
        )
        return None
    contributors: list[dict[str, str]] = []
    value, origin = resolver.lookup(ref.name, ref.default)
    if origin == "inline_default":
        value = resolver._resolve_text(
            ref.default or "", path, issues, contributors
        )
    contributors.insert(0, {"name": ref.name, "source": origin})
    Resolver._record_contributors(path, contributors, provenance)
    convert = node.env_convert or "string"
    return _convert(value, node, path, issues, convert=convert)


def _convert(value: str, node: Node, path: str, issues: list[ValueIssue], *, convert: str | None = None) -> Any:
    """Convert a resolved placeholder string to the type the node declares.

    `value` is always the text to convert, in both call sites: the quoted form
    and the unquoted `TemplateRef` form. There is deliberately no second
    parameter for it, because an earlier revision had one that defaulted to
    None and silently turned every quoted placeholder into the literal "None".
    """
    convert = convert or (node.env_convert or "string")
    if convert == "string":
        return value
    if convert == "bool":
        if value == "true":
            return True
        if value == "false":
            return False
        issues.append(
            ValueIssue(path, "env_conversion", "Boolean conversion accepts only 'true' or 'false'")
        )
        return None
    text = value.strip()
    if not text:
        issues.append(ValueIssue(path, "env_conversion", "Empty value cannot be converted"))
        return None
    try:
        number: int | float
        if convert == "int":
            if not _INTEGER_RE.fullmatch(text):
                raise ValueError("not an integer")
            number = int(text)
            if not MIN_EXACT_INT <= number <= MAX_EXACT_INT:
                raise ValueError("outside the exact integer range")
        else:
            if not _DECIMAL_RE.fullmatch(text):
                raise ValueError("not a decimal number")
            number = float(text)
            if number != number or number in (float("inf"), float("-inf")):
                raise ValueError("not finite")
    except ValueError:
        issues.append(ValueIssue(path, "env_conversion", f"Value cannot be converted to {convert}"))
        return None
    return number


def _escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def effective_at(
    stored: Any,
    node: Node | None,
    resolver: Resolver,
    path: str,
    *,
    provenance: dict[str, Any] | None = None,
) -> tuple[Any, list[ValueIssue]]:
    """Effective value of one subtree, with defaults applied inside it."""
    if node is None or stored is MISSING or is_missing(stored):
        if node is not None and node.has_default:
            if provenance is not None:
                provenance[path or "/"] = {"kind": "default"}
            return node.default, []
        return MISSING, []
    issues: list[ValueIssue] = []
    filled = _with_defaults(stored, node, path, issues, provenance)
    resolved = resolve_value(filled, node, resolver, path, issues, provenance=provenance)
    return resolved, issues


def build_effective(
    stored: Any,
    node: Node,
    resolver: Resolver,
    *,
    provenance: dict[str, Any] | None = None,
) -> tuple[Any, list[ValueIssue]]:
    """Effective snapshot: resolved, defaulted and validated values (SPEC.md 6)."""
    issues: list[ValueIssue] = []
    value = _with_defaults(stored, node, "", issues, provenance)
    value = resolve_value(value, node, resolver, "", issues, provenance=provenance)
    return value, issues


def _with_defaults(
    stored: Any,
    node: Node | None,
    path: str,
    issues: list[ValueIssue],
    provenance: dict[str, Any] | None,
) -> Any:
    """Insert effective defaults for absent optional fields; source is untouched."""
    if node is None:
        return stored
    if stored is _MISSING:
        if node.has_default:
            if provenance is not None:
                provenance[path or "/"] = {"kind": "default"}
            return node.default
        return _MISSING
    if node.type == "union":
        shape = _shape_of(stored)
        option = next(
            (
                candidate
                for candidate in node.option_nodes or ()
                if _accepts(candidate, shape)
            ),
            None,
        )
        if option is not None:
            return _with_defaults(stored, option, path, issues, provenance)
    if isinstance(stored, dict) and node.type == "object":
        result: dict[str, Any] = {}
        names = set(node.children or {})
        for name, child in (node.children or {}).items():
            if name in stored:
                result[name] = _with_defaults(
                    stored[name], child, f"{path}/{_escape(name)}", issues, provenance
                )
            else:
                filled = _with_defaults(_MISSING, child, f"{path}/{_escape(name)}", issues, provenance)
                if filled is not _MISSING:
                    result[name] = filled
        for key, item in stored.items():
            if key in names:
                continue
            child = node.additional_children if node.additional_children is not None else None
            if child is not None and not _key_allowed(node, key):
                child = None
            result[key] = _with_defaults(item, child, f"{path}/{_escape(key)}", issues, provenance)
        return result
    if isinstance(stored, list) and node.type == "array":
        return [
            _with_defaults(item, array_item_node(node, index), f"{path}/{index}", issues, provenance)
            for index, item in enumerate(stored)
        ]
    return stored


def _key_allowed(node: Node, key: str) -> bool:
    if node.key_enum and key not in node.key_enum:
        return False
    return not node.key_pattern or re.fullmatch(node.key_pattern, key) is not None


def _template_reference(text: str, start: int) -> tuple[int, str, str | None] | None:
    """Parse one balanced `${NAME}` or `${NAME:-default}` reference."""
    depth = 1
    index = start + 2
    separator = -1
    while index < len(text):
        if text.startswith("${", index):
            depth += 1
            index += 2
            continue
        char = text[index]
        if depth == 1 and separator < 0 and text.startswith(":-", index):
            separator = index
            index += 2
            continue
        if char == "}":
            depth -= 1
            if depth == 0:
                break
        index += 1
    if depth != 0:
        return None
    raw_name = text[start + 2 : separator if separator >= 0 else index]
    if not _NAME_RE.fullmatch(raw_name):
        return None
    default = text[separator + 2 : index] if separator >= 0 else None
    if default and "${" in default:
        cursor = 0
        while cursor < len(default):
            nested = default.find("${", cursor)
            if nested < 0:
                break
            parsed = _template_reference(default, nested)
            if parsed is None:
                return None
            cursor = parsed[0]
    return index + 1, raw_name, default


def _reference_end(text: str, start: int) -> int:
    """End of a malformed reference without consuming a following reference."""
    depth = 1
    index = start + 2
    while index < len(text):
        if text.startswith("${", index):
            depth += 1
            index += 2
            continue
        if text[index] == "}":
            depth -= 1
            index += 1
            if depth == 0:
                return index
            continue
        index += 1
    return len(text)


class _Missing:
    """Sentinel for an absent value; distinct from an explicit null."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return "<missing>"


_MISSING = _Missing()
MISSING = _MISSING


def is_missing(value: Any) -> bool:
    return value is _MISSING