"""Config object model (SPEC.md 10.2, SPEC_service.md section 15).

A Config bundles data with origin metadata and the operations a host needs to
load, update, save and re-apply configuration. Layer order is host-managed;
aiset supplies creation, merge and metadata, never a fixed layer policy.

Mount grammar (chosen and documented here, as required by SPEC.md 10.2):

    mount      := segment ( "." segment )*
    segment    := name | selector
    name       := plain characters, with a literal dot written as "\\."
    selector   := "[" field "=" value "]"

`a.b` selects object keys; `items.[id=myworker]` selects the array element whose
`id` equals `myworker`. A selector that matches zero elements, or more than one,
is an explicit error: aiset never guesses an ambiguous mount.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from .descriptor import compile_descriptor
from .errors import BadRequest, DescriptorError, NotFound
from .jsonsrc import Document, TemplateRef
from .merge import merge
from .service import ChangeEvent, Principal, Service, SetResult, Subscription
from .store import Settings, Store, revision_of_bytes

IDENTITY_FIELDS = ("id", "name", "key")


@dataclass
class Origin:
    """Where a Config came from (SPEC.md 10.2)."""

    file: str
    loaded_at: str
    mount: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"file": self.file, "loaded_at": self.loaded_at, "mount": self.mount}


def split_mount(mount: str) -> list[str]:
    """Split a mount string into segments, honouring `\\.` and `[field=value]`."""
    if mount == "":
        return []
    segments: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(mount):
        char = mount[index]
        if char == "\\" and index + 1 < len(mount):
            current.append(mount[index + 1])
            index += 2
            continue
        if char == ".":
            segments.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    segments.append("".join(current))
    if any(segment == "" for segment in segments):
        raise DescriptorError(f"Empty mount segment in {mount!r}")
    return segments


def resolve_mount(data: Any, mount: str) -> tuple[Any, Any]:
    """Return (container, key) for a mount; ambiguous selectors are errors."""
    segments = split_mount(mount)
    if not segments:
        raise DescriptorError("Mount must not be empty")
    container = data
    for position, segment in enumerate(segments[:-1]):
        container = _step(container, segment, mount, position)
    last = segments[-1]
    if last.startswith("[") and last.endswith("]"):
        field, _, expected = last[1:-1].partition("=")
        if not field or not expected:
            raise DescriptorError(f"Malformed identity selector {last!r} in {mount!r}")
        index = _identity_index(container, field, expected, mount)
        return container, index
    return container, last


def _step(container: Any, segment: str, mount: str, position: int) -> Any:
    if segment.startswith("[") and segment.endswith("]"):
        field, _, expected = segment[1:-1].partition("=")
        if not field or not expected:
            raise DescriptorError(f"Malformed identity selector {segment!r} in {mount!r}")
        container = container[_identity_index(container, field, expected, mount)]
    elif isinstance(container, list):
        raise DescriptorError(f"Segment {segment!r} at position {position} requires a selector in {mount!r}")
    elif isinstance(container, dict):
        if segment not in container:
            raise DescriptorError(f"Missing mount segment {segment!r} in {mount!r}")
        container = container[segment]
    else:
        raise DescriptorError(f"Mount {mount!r} does not address a container")
    return container


def _identity_index(container: Any, field: str, expected: str, mount: str) -> int:
    if not isinstance(container, list):
        raise DescriptorError(f"Selector [{field}={expected}] in {mount!r} requires an array")
    matches = [
        index
        for index, item in enumerate(container)
        if isinstance(item, dict) and field in item and str(item[field]) == expected
    ]
    if not matches:
        raise DescriptorError(f"Selector [{field}={expected}] matches no element in {mount!r}")
    if len(matches) > 1:
        raise DescriptorError(
            f"Selector [{field}={expected}] is ambiguous in {mount!r}: {len(matches)} matches"
        )
    return matches[0]


def place_mount(data: dict[str, Any], mount: str | None, value: Any) -> dict[str, Any]:
    """Return a copy of `data` with `value` placed at `mount`."""
    result = copy.deepcopy(data)
    if not mount:
        if not isinstance(value, dict):
            raise DescriptorError("The root mount requires an object value")
        return value
    container, key = resolve_mount(result, mount)
    if isinstance(container, list):
        container[int(key) if isinstance(key, int) else key] = value
    else:
        container[str(key)] = value
    return result


def _mounted_view(value: dict[str, Any], mount: str | None) -> dict[str, Any]:
    """Build a derived mount view without changing the editable base."""
    if not mount:
        return copy.deepcopy(value)
    segments = split_mount(mount)
    if any(segment.startswith("[") and segment.endswith("]") for segment in segments):
        raise DescriptorError("A standalone Config mount cannot start with an identity selector")
    result: Any = copy.deepcopy(value)
    for segment in reversed(segments):
        result = {segment: result}
    return result


class Config:
    """Host-facing configuration object."""

    def __init__(
        self,
        data: dict[str, Any],
        *,
        origin: Origin,
        store: Store,
        service: Service | None = None,
        descriptor_revision: str = "",
        principal: Principal | None = None,
        editable_data: dict[str, Any] | None = None,
    ) -> None:
        self.editable_data = copy.deepcopy(editable_data if editable_data is not None else data)
        self.data = copy.deepcopy(data)
        self.origin = origin
        self.store = store
        self.service = service
        self.descriptor_revision = descriptor_revision
        self.principal = principal
        self.revision = revision_of_bytes(_bytes(self.editable_data))
        self.metadata: dict[str, Any] = {"origin": origin.to_dict(), "subscriptions": []}

    @classmethod
    def load(
        cls,
        path: str | Path,
        *,
        mount: str | None = None,
        typedef_sources: Sequence[str] = (),
        descriptor_path: str | Path | None = None,
        settings: Settings | None = None,
        principal: Principal | None = None,
        service: Service | None = None,
    ) -> "Config":
        """Load a JSON5/template file into a Config, optionally mounted in a base."""
        settings = settings or Settings()
        store = Store("config", path, settings)
        _, revision, text = store.read()
        parsed = Document(text, origin=Path(path).name)
        value = parsed.stored_value(parsed.root)
        if not isinstance(value, dict):
            raise DescriptorError("A Config must be an object document")
        bound_service = service
        descriptor_revision = ""
        if descriptor_path:
            descriptor_source = Path(descriptor_path).read_text(encoding="utf-8")
            compiled = compile_descriptor(
                descriptor_source,
                typedef_sources=typedef_sources,
                strict=True,
            )
            descriptor_revision = compiled.revision
            if bound_service is None:
                bound_service = Service(settings)
            bound_service.register(
                "config",
                path,
                descriptor_source,
                typedef_sources=typedef_sources,
            )
        origin = Origin(
            file=str(path),
            loaded_at=datetime.now(timezone.utc).isoformat(),
            mount=mount,
        )
        config = cls(
            _mounted_view(value, mount),
            origin=origin,
            store=store,
            service=bound_service,
            descriptor_revision=descriptor_revision,
            principal=principal,
            editable_data=value,
        )
        config.revision = revision
        return config

    def update(
        self,
        other: "Config | dict[str, Any]",
        *,
        prefer: str = "base",
        array_mode: str = "replace",
    ) -> "Config":
        """Merge another Config or mapping onto this one; the base is unchanged.

        `prefer` follows `aiset.merge`: the default keeps this Config on every
        conflict, `"update"` restores the historical override semantics.
        """
        update = other.data if isinstance(other, Config) else other
        merged = merge(self.data, update, prefer=prefer, array_mode=array_mode)
        origin = Origin(
            file=f"{self.origin.file}+update",
            loaded_at=datetime.now(timezone.utc).isoformat(),
            mount=self.origin.mount,
        )
        updated = Config(
            merged,
            origin=origin,
            store=self.store,
            service=self.service,
            descriptor_revision=self.descriptor_revision,
            principal=self.principal,
            editable_data=self.editable_data,
        )
        updated.revision = self.revision
        return updated

    def reload(self) -> "Config":
        data, _, text = self.store.read()
        parsed = Document(text, origin=self.store.path.name)
        value = parsed.stored_value(parsed.root)
        if not isinstance(value, dict):
            raise DescriptorError("A Config must be an object document")
        self.editable_data = value
        self.data = _mounted_view(value, self.origin.mount)
        self.revision = revision_of_bytes(data)
        return self

    def save(
        self,
        *,
        expected_revision: str | None = None,
        expected_descriptor_revision: str | None = None,
        principal: Principal | None = None,
        pointer: str = "",
        value_text: str | None = None,
    ) -> SetResult:
        """Persist through the service pipeline; without a service this is a raw write."""
        if self.service is None:
            raise NotFound("This Config is not bound to a service")
        if value_text is None:
            raise BadRequest(
                "save requires an explicit pointer and value_text; Config views "
                "are never reserialized as document roots"
            )
        result = self.service.set(
            self.store.document_id,
            pointer,
            value_text,
            expected_revision=expected_revision or self.revision,
            expected_descriptor_revision=(
                expected_descriptor_revision or self.descriptor_revision
            ),
            principal=principal or self.principal or Principal.demo(),
        )
        self.reload()
        return result

    def subscribe(
        self, paths: Sequence[str], callback: Callable[[ChangeEvent], Any], *, principal: Principal
    ) -> Subscription:
        if self.service is None:
            raise NotFound("This Config is not bound to a service")
        return self.service.subscribe(self.store.document_id, paths, callback, principal=principal)

    def rollback(self, reason: str, *, principal: Principal) -> SetResult:
        if self.service is None:
            raise NotFound("This Config is not bound to a service")
        return self.service.rollback(self.store.document_id, reason, principal=principal)

    def on_probe_changes(self, callback: Callable[..., Any]) -> None:
        if self.service is None:
            raise NotFound("This Config is not bound to a service")
        self.service.on_probe_changes(callback)

    def on_after_save(self, callback: Callable[..., Any]) -> None:
        if self.service is None:
            raise NotFound("This Config is not bound to a service")
        self.service.on_after_save(callback)

    def path(self, mount: str | None = None) -> Any:
        """Read a mounted value using the documented mount grammar."""
        if not mount:
            return self.data
        container, key = resolve_mount(self.data, mount)
        return container[key]


def _dump(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, indent=2, default=_plain)


def _bytes(value: Any) -> bytes:
    import json

    return json.dumps(value, ensure_ascii=False, default=_plain).encode("utf-8")


def _plain(value: Any) -> Any:
    """Placeholder references serialize to their source text, never to a secret."""
    if isinstance(value, TemplateRef):
        return value.source_text()
    return str(value)