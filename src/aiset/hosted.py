"""Host-owned storage for registered documents.

The host implements persistence and atomic revision checks; this module never
opens a file or connects to a database.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any, Protocol, Sequence

from .errors import (
    AisetError,
    BadRequest,
    Forbidden,
    NotFound,
    PayloadTooLarge,
    RevisionRequired,
    RevisionConflict,
    StorageError,
    Unauthorized,
    UnsupportedCapability,
)
from .descriptor import CompiledDescriptor, Node, compile_descriptor, node_at
from .jsonsrc import Document, PLACEHOLDER_RE, TemplateRef
from .merge import merge
from .pointer import child_pointer, format_pointer, parse_pointer
from .resolver import Resolver, build_effective
from .service import (
    Principal, Service, SourceService, _authorize_source_candidate, _candidate_changed_paths,
)


@dataclass(frozen=True)
class HostSnapshot:
    """The exact stored bytes and opaque revision returned by a host store."""

    source: bytes
    revision: str


class HostStore(Protocol):
    """A host-owned, atomically revision-checked document store."""

    def read(self, document_id: str, tenant_id: str | None) -> HostSnapshot:
        """Return the document snapshot, or raise NotFound if it is absent."""
        ...

    def write(
        self,
        document_id: str,
        tenant_id: str | None,
        source: bytes,
        *,
        expected_revision: str,
    ) -> str:
        """Atomically replace bytes if the revision matches and return the new revision."""
        ...

    def create(self, document_id: str, tenant_id: str | None, source: bytes) -> str:
        """Atomically create absent bytes and return their revision, or raise RevisionConflict."""
        ...


@dataclass(frozen=True)
class OpaqueResult:
    """Byte-exact opaque content and its host-supplied revision."""

    document: str
    source: bytes
    revision: str
    validation_authority: str = "none"


@dataclass(frozen=True)
class _Registration:
    """Host-store policy for one allowlisted opaque document."""

    per_principal: bool
    max_bytes: int


class HostedService:
    """Use a host-provided store for opaque, optionally tenant-scoped documents."""

    def __init__(self, store: HostStore) -> None:
        """Keep a host store for revision-checked reads and writes."""
        self.store = store
        self._documents: dict[str, _Registration] = {}

    def register(
        self,
        document_id: str,
        *,
        opaque: bool,
        per_principal: bool = False,
        max_bytes: int,
    ) -> None:
        """Register an opaque document ID, tenant policy and maximum byte size."""
        if not isinstance(document_id, str) or not document_id:
            raise BadRequest("document_id must be a non-empty string")
        if opaque is not True:
            raise UnsupportedCapability("Only opaque hosted documents are supported")
        if not isinstance(per_principal, bool):
            raise BadRequest("per_principal must be a boolean")
        if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 0:
            raise BadRequest("max_bytes must be a non-negative integer")
        self._documents[document_id] = _Registration(per_principal, max_bytes)

    def _registration(self, document_id: str) -> _Registration:
        """Return an allowlisted registration or raise NotFound."""
        if not isinstance(document_id, str) or not document_id:
            raise BadRequest("document_id must be a non-empty string")
        registration = self._documents.get(document_id)
        if registration is None:
            raise NotFound("Unknown document")
        return registration

    def _tenant(
        self, registration: _Registration, principal: Principal, tenant_id: str | None
    ) -> str | None:
        """Resolve the target tenant without allowing unprivileged cross-tenant access."""
        return _resolve_tenant(registration.per_principal, principal, tenant_id)

    def capabilities(self, document_id: str, *, principal: Principal) -> dict[str, object]:
        """Return the declared opaque-document capabilities for an authorized principal."""
        registration = self._registration(document_id)
        self._require(principal, "settings_read_source")
        return {
            "opaque": True,
            "per_principal": registration.per_principal,
            "max_bytes": registration.max_bytes,
            "validation_authority": "none",
        }

    def load(
        self, document_id: str, *, principal: Principal, tenant_id: str | None = None
    ) -> OpaqueResult:
        """Return a byte-exact opaque document selected by the authenticated tenant."""
        registration = self._registration(document_id)
        self._require(principal, "settings_read_source")
        tenant = self._tenant(registration, principal, tenant_id)
        snapshot = self.store.read(document_id, tenant)
        if not isinstance(snapshot, HostSnapshot) or not isinstance(snapshot.source, bytes):
            raise StorageError("Host store returned an invalid snapshot")
        self._check_revision(snapshot.revision)
        self._check_size(snapshot.source, registration)
        return OpaqueResult(document_id, snapshot.source, snapshot.revision)

    def set(
        self,
        document_id: str,
        source: bytes,
        *,
        expected_revision: str | None,
        principal: Principal,
        tenant_id: str | None = None,
    ) -> OpaqueResult:
        """Replace opaque bytes with a host-enforced compare-and-swap."""
        registration = self._registration(document_id)
        self._require(principal, "settings_write")
        tenant = self._tenant(registration, principal, tenant_id)
        self._check_source(source, registration)
        if not isinstance(expected_revision, str) or not expected_revision:
            raise RevisionRequired("expected_revision is required")
        revision = self.store.write(
            document_id, tenant, source, expected_revision=expected_revision
        )
        self._check_committed_revision(revision)
        return OpaqueResult(document_id, source, revision)

    def create(
        self,
        document_id: str,
        source: bytes,
        *,
        principal: Principal,
        tenant_id: str | None = None,
    ) -> OpaqueResult:
        """Create an absent opaque document without replacing existing bytes."""
        registration = self._registration(document_id)
        self._require(principal, "settings_write")
        tenant = self._tenant(registration, principal, tenant_id)
        self._check_source(source, registration)
        revision = self.store.create(document_id, tenant, source)
        self._check_committed_revision(revision)
        return OpaqueResult(document_id, source, revision)

    @staticmethod
    def _require(principal: Principal, permission: str) -> None:
        """Enforce one standard permission for a principal."""
        if principal is None:
            raise Unauthorized("A principal is required")
        if not principal.has(permission):
            raise Forbidden(f"Principal lacks {permission}")

    @staticmethod
    def _check_revision(revision: str) -> None:
        """Reject a missing or invalid revision returned by the host."""
        if not isinstance(revision, str) or not revision:
            raise StorageError("Host store returned an invalid revision")

    @staticmethod
    def _check_committed_revision(revision: str) -> None:
        """Report an invalid receipt without claiming that the host did not commit."""
        if not isinstance(revision, str) or not revision:
            raise StorageError(
                "Host store returned an invalid revision; the write may have committed, re-read"
            )

    @staticmethod
    def _check_size(source: bytes, registration: _Registration) -> None:
        """Reject bytes exceeding the registered document limit."""
        if len(source) > registration.max_bytes:
            raise PayloadTooLarge(f"Document exceeds {registration.max_bytes} bytes")

    def _check_source(self, source: bytes, registration: _Registration) -> None:
        """Check opaque byte input without parsing or validating its content."""
        if not isinstance(source, bytes):
            raise BadRequest("source must be bytes")
        self._check_size(source, registration)


def _resolve_tenant(
    per_principal: bool, principal: Principal, tenant_id: str | None
) -> str | None:
    """Resolve a tenant, requiring administrator permission for another tenant."""
    if principal is None:
        raise Unauthorized("A principal is required")
    if not per_principal:
        if tenant_id is not None:
            raise BadRequest("tenant_id is not applicable to this document")
        return None
    if tenant_id is not None and (not isinstance(tenant_id, str) or not tenant_id):
        raise BadRequest("tenant_id must be a non-empty string")
    if principal.tenant_id is not None and (
        not isinstance(principal.tenant_id, str) or not principal.tenant_id
    ):
        raise Unauthorized("A valid principal tenant is required")
    target = tenant_id if tenant_id is not None else principal.tenant_id
    if target is None:
        raise Unauthorized("A tenant is required")
    if target != principal.tenant_id and not principal.has("settings_admin"):
        raise Forbidden("Principal cannot select another tenant")
    return target


@dataclass(frozen=True)
class LayerSnapshots:
    """A consistent host snapshot of the user, published and private documents."""

    user: HostSnapshot
    published: HostSnapshot
    private: HostSnapshot


class LayerStore(Protocol):
    """Host storage for consistent reads and atomic single-layer writes."""

    def read_layers(self, document_id: str, tenant_id: str | None) -> LayerSnapshots:
        """Return all three layers from one consistent snapshot."""
        ...

    def write_layer(
        self, document_id: str, tenant_id: str | None, layer: str, source: bytes,
        *, expected_revisions: dict[str, str],
    ) -> str:
        """Atomically compare every captured revision and replace one layer."""
        ...


@dataclass(frozen=True)
class LayerWriteResult:
    """Receipt for one host-persisted layer; it contains no source data."""

    document: str
    layer: str
    revision: str
    descriptor_revision: str
    stored: bool = True


@dataclass(frozen=True)
class _LayerRegistration:
    """Compiled source engine and host-supplied layer boundaries."""

    engine: SourceService
    per_principal: bool
    published_paths: tuple[str, ...]
    private_paths: tuple[str, ...]
    key_paths: tuple[str, ...]


_LAYERS = ("user", "published", "private")


def _overlaps(path: str, boundary: str) -> bool:
    """Return whether two canonical JSON pointers intersect as subtrees."""
    return path == boundary or path.startswith(boundary + "/") or boundary.startswith(path + "/")


def _contains_marker(value: Any) -> bool:
    """Check a key field or container for the non-persistable redaction marker."""
    if isinstance(value, dict):
        return any(_contains_marker(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_marker(item) for item in value)
    if isinstance(value, TemplateRef):
        return value.default == "REDACTED"
    if isinstance(value, str):
        return value == "REDACTED" or any(
            match.group(2) == "REDACTED" for match in PLACEHOLDER_RE.finditer(value)
        )
    return False


def _private_covered(value: Any, paths: Sequence[str], path: str = "") -> bool:
    """Require every private-layer value to be covered by the host's policy."""
    if any(path == p or path.startswith(p + "/") for p in paths):
        return True
    if isinstance(value, dict):
        if not value:
            return not path or any(p.startswith(path + "/") for p in paths)
        return all(
            _private_covered(item, paths, child_pointer(path, key))
            for key, item in value.items()
        )
    if isinstance(value, list):
        if not value:
            return any(p.startswith(path + "/") for p in paths)
        return all(
            _private_covered(item, paths, child_pointer(path, str(i)))
            for i, item in enumerate(value)
        )
    return False


def _static_boundary(root: Node, path: str) -> str:
    """Conservatively hide a whole dynamic container when its descendant is private."""
    node = root
    tokens: list[str] = []
    for token in parse_pointer(path):
        if node.type != "object" or not node.children or token not in node.children:
            return format_pointer(tokens)
        node = node.children[token]
        tokens.append(token)
    return format_pointer(tokens)


def _secret_boundaries(node: Node, path: str = "") -> list[str]:
    """Return safe fixed boundaries covering secret and mixed dynamic nodes."""
    if node.secret:
        return [path]
    if node.type in ("array", "union") or node.additional_children is not None:
        if _has_secret(node):
            return [path]
    found = []
    for name, child in (node.children or {}).items():
        found.extend(_secret_boundaries(child, child_pointer(path, name)))
    return found


def _has_secret(node: Node | None) -> bool:
    """Return whether a compiled subtree has a secret node."""
    if node is None:
        return False
    return bool(
        node.secret
        or any(_has_secret(child) for child in (node.children or {}).values())
        or any(_has_secret(child) for child in node.option_nodes or ())
        or _has_secret(node.item_node)
        or _has_secret(node.additional_children)
    )


def _hidden_paths(registration: _LayerRegistration, principal: Principal) -> tuple[str, ...]:
    """Resolve hidden nodes to fixed boundaries safe for values and metadata."""
    paths = list(registration.key_paths)
    if not principal.has("settings_admin") or not principal.has("settings_read_secret"):
        paths.extend(registration.private_paths)
    if not principal.has("settings_read_secret"):
        paths.extend(_secret_boundaries(registration.engine.descriptor.root))
    return tuple(_static_boundary(registration.engine.descriptor.root, p) for p in paths)


_HIDDEN = object()


def _project_value(value: Any, hidden: Sequence[str], path: str = "") -> Any:
    """Remove inaccessible fixed subtrees from an effective value."""
    if path in hidden:
        return _HIDDEN
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            projected = _project_value(item, hidden, child_pointer(path, key))
            if projected is not _HIDDEN:
                result[key] = projected
        return result
    return value


def _project_descriptor(node: dict[str, Any], hidden: Sequence[str], path: str = "") -> dict[str, Any] | None:
    """Drop hidden descriptor subtrees and value-bearing metadata on their ancestors."""
    if path in hidden:
        return None
    if any(p.startswith(path + "/") for p in hidden):
        safe = {"type", "required", "nullable", "apply", "secret", "read_only", "children"}
        for key in list(node):
            if key not in safe:
                del node[key]
    children = node.get("children")
    if node.get("type") == "object" and isinstance(children, dict):
        for name, child in list(children.items()):
            projected = _project_descriptor(child, hidden, child_pointer(path, name))
            if projected is None:
                del children[name]
    return node


def _published_writable(view: dict[str, Any], node: Node, *, root: bool = True) -> None:
    """Lift one published read-only boundary while retaining explicit child restrictions."""
    if not root and node.raw.get("read_only") is True:
        return
    view["read_only"] = False
    children = view.get("children")
    if node.type == "object" and isinstance(children, dict):
        for name, child in (node.children or {}).items():
            if name in children:
                _published_writable(children[name], child, root=False)
    elif node.type == "array" and node.item_node is not None and isinstance(children, dict):
        _published_writable(children, node.item_node, root=False)
    options = view.get("children_options")
    if isinstance(options, list):
        for item, child in zip(options, node.option_nodes or ()):
            _published_writable(item, child, root=False)
    additional = view.get("additional_children")
    if isinstance(additional, dict) and node.additional_children is not None:
        _published_writable(additional, node.additional_children, root=False)


def _lift_read_only(node: Node, *, root: bool = True) -> None:
    """Lift inherited published restrictions without changing explicit child restrictions."""
    if not root and node.raw.get("read_only") is True:
        return
    node.read_only = False
    for child in (node.children or {}).values():
        _lift_read_only(child, root=False)
    for child in node.option_nodes or ():
        _lift_read_only(child, root=False)
    if node.item_node is not None:
        _lift_read_only(node.item_node, root=False)
    if node.additional_children is not None:
        _lift_read_only(node.additional_children, root=False)


def _view_node(root: dict[str, Any], path: str) -> dict[str, Any] | None:
    """Find a fixed object-child node in an exported descriptor."""
    node = root
    for token in parse_pointer(path):
        children = node.get("children")
        if node.get("type") != "object" or not isinstance(children, dict) or token not in children:
            return None
        node = children[token]
    return node


@dataclass
class _TreeRegistration:
    """Descriptor inputs for a source-free composed tree."""

    document_id: str
    descriptor: CompiledDescriptor
    resolver: Resolver


@dataclass
class _TreeSnapshot:
    """Projected data and metadata passed to the shared tree builder."""

    registration: _TreeRegistration
    document: Document
    revision: str
    provenance: dict[str, Any]
    invalid_on_disk: bool = False
    loaded_from: str = "composed"


def _redact_keys(value: Any, paths: Sequence[str], path: str = "") -> Any:
    """Produce a JSON-compatible read-only representation with key fields redacted."""
    if path in paths:
        return "REDACTED"
    if isinstance(value, dict):
        return {key: _redact_keys(item, paths, child_pointer(path, key)) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_keys(item, paths, child_pointer(path, str(i))) for i, item in enumerate(value)]
    if isinstance(value, TemplateRef):
        return value.source_text()
    return value


def _template_paths(value: Any, path: str = "") -> set[str]:
    """Find source or effective values that must not be edited as synthetic literals."""
    if isinstance(value, TemplateRef) or (
        isinstance(value, str) and PLACEHOLDER_RE.search(value)
    ):
        return {path}
    if isinstance(value, dict):
        return set().union(*(
            _template_paths(item, child_pointer(path, key)) for key, item in value.items()
        ))
    if isinstance(value, list):
        return set().union(*(
            _template_paths(item, child_pointer(path, str(index)))
            for index, item in enumerate(value)
        ))
    return set()


class LayeredService:
    """Prepare and persist one authorized JSON5 layer through a host store."""

    def __init__(self, store: LayerStore) -> None:
        """Use a host store that owns consistent reads and atomic writes."""
        self.store = store
        self._documents: dict[str, _LayerRegistration] = {}

    def register(
        self, document_id: str, engine: SourceService, *,
        published_paths: Sequence[str], private_paths: Sequence[str],
        key_paths: Sequence[str], per_principal: bool = True,
    ) -> None:
        """Register a composite ID and explicit host-owned JSON Pointer boundaries."""
        if not isinstance(document_id, str) or not document_id:
            raise BadRequest("document_id must be a non-empty string")
        if not isinstance(engine, SourceService) or not isinstance(per_principal, bool):
            raise BadRequest("A source engine and boolean tenant policy are required")

        def boundaries(paths: Sequence[str]) -> tuple[str, ...]:
            """Validate a sequence of declared, non-root JSON pointers."""
            if not isinstance(paths, Sequence) or isinstance(paths, (str, bytes)):
                raise BadRequest("Layer boundaries must be sequences of JSON pointers")
            result = []
            for path in paths:
                tokens = parse_pointer(path)
                if not tokens or format_pointer(tokens) != path or node_at(engine.descriptor, path) is None:
                    raise BadRequest("Layer boundaries must address declared non-root nodes")
                result.append(path)
            return tuple(result)

        published = boundaries(published_paths)
        private = boundaries(private_paths)
        keys = boundaries(key_paths)
        if any(_static_boundary(engine.descriptor.root, p) != p for p in published):
            raise UnsupportedCapability("Published boundaries must address fixed object fields")
        if any(not node_at(engine.descriptor, path).read_only for path in published):
            raise BadRequest("Published boundaries must be read-only in the descriptor")
        if any(not any(_overlaps(key, path) for path in private + published) for key in keys):
            raise BadRequest("Server key boundaries must belong to a protected layer")
        self._documents[document_id] = _LayerRegistration(
            engine, per_principal, published, private, keys
        )

    def descriptor(self, document_id: str, *, principal: Principal) -> dict[str, Any]:
        """Return a principal-specific descriptor without private metadata."""
        HostedService._require(principal, "settings_read_source")
        registration = self._registration(document_id)
        descriptor = registration.engine.descriptor
        view = descriptor.to_authorized_dict()
        if principal.has("settings_admin") and principal.has("settings_write"):
            for path in registration.published_paths:
                source_node = node_at(descriptor, path)
                view_node = _view_node(view["root"], path)
                if source_node is not None and view_node is not None:
                    _published_writable(view_node, source_node)
        root = _project_descriptor(view["root"], _hidden_paths(registration, principal))
        view["root"] = root if root is not None else {"type": descriptor.root.type, "read_only": True}
        return view

    def load(
        self, document_id: str, *, principal: Principal, tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """Return an authorized composed value and the user-layer revision."""
        HostedService._require(principal, "settings_read_effective")
        registration = self._registration(document_id)
        tenant = _resolve_tenant(registration.per_principal, principal, tenant_id)
        snapshot, sources = self._read_layers(document_id, tenant, registration)
        return self._loaded(document_id, registration, snapshot, sources, principal)

    @staticmethod
    def _loaded(
        document_id: str, registration: _LayerRegistration, snapshot: LayerSnapshots,
        sources: list[str], principal: Principal,
    ) -> dict[str, Any]:
        """Project one consistent snapshot into a client-safe effective value."""
        value = registration.engine.compose(sources)
        projected = _project_value(value, _hidden_paths(registration, principal))
        revisions = {"user": snapshot.user.revision, "published": snapshot.published.revision}
        if principal.has("settings_admin") and principal.has("settings_read_secret"):
            revisions["private"] = snapshot.private.revision
        return {
            "document": document_id, "revision": snapshot.user.revision,
            "descriptor_revision": registration.engine.descriptor.revision,
            "effective": None if projected is _HIDDEN else projected,
            "composed": True, "layer_revisions": revisions,
        }

    def tree(
        self, document_id: str, *, principal: Principal, tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """Return a composed editor tree built only from authorized data."""
        from .tree import build_tree

        HostedService._require(principal, "settings_read_effective")
        registration = self._registration(document_id)
        tenant = _resolve_tenant(registration.per_principal, principal, tenant_id)
        snapshot, sources = self._read_layers(document_id, tenant, registration)
        loaded = self._loaded(document_id, registration, snapshot, sources, principal)
        descriptor = self.descriptor(document_id, principal=principal)
        projected = compile_descriptor(json.dumps({
            key: value for key, value in descriptor.items()
            if value is not None and key != "revision"
        }))
        value = loaded["effective"]
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        state = _TreeSnapshot(
            _TreeRegistration(document_id, projected, Resolver(overrides={}, dotenv={}, environ={})),
            Document(text), loaded["revision"], {},
        )
        tree = build_tree(state, view="source", limits=registration.engine.settings.limits)
        tree["descriptor_revision"] = loaded["descriptor_revision"]
        tree["composed"] = True
        tree["warning"] = "This is a composed view, not an exact source file."
        tree["layer_revisions"] = loaded["layer_revisions"]
        self._tree_capabilities(tree["node"], registration, principal)
        stored = [registration.engine._document(source) for source in sources]
        combined = stored[0].stored_value(stored[0].root)
        for document in stored[1:]:
            combined = merge(combined, document.stored_value(document.root), prefer="update")
        unsafe = _template_paths(combined) | _template_paths(loaded["effective"])
        self._restrict_synthetic_edits(tree["node"], unsafe)
        return tree

    @classmethod
    def _restrict_synthetic_edits(cls, node: dict[str, Any], paths: set[str]) -> None:
        """Require original-source editing when synthetic values could replace templates."""
        path = node["path"]
        if any(p == path or p.startswith(path + "/") for p in paths):
            node["capabilities"]["edit"] = False
        for child in node.get("children", []) + node.get("items", []):
            cls._restrict_synthetic_edits(child, paths)

    def source(
        self, document_id: str, layer: str | None, *, principal: Principal,
        tenant_id: str | None = None, confirm_keys: bool = False,
    ) -> dict[str, Any]:
        """Return an authorized layer source, redacting keys unless explicitly confirmed."""
        HostedService._require(principal, "settings_read_source")
        registration = self._registration(document_id)
        tenant = _resolve_tenant(registration.per_principal, principal, tenant_id)
        if layer not in _LAYERS:
            raise BadRequest("Unknown layer")
        is_admin = principal.has("settings_admin") and principal.has("settings_read_secret")
        if layer == "private" and not is_admin:
            raise Forbidden("Principal cannot read this layer")
        if not isinstance(confirm_keys, bool):
            raise BadRequest("confirm_keys must be a boolean")
        if confirm_keys and not is_admin:
            raise Forbidden("Only an administrator can confirm key disclosure")
        snapshot, sources = self._read_layers(document_id, tenant, registration)
        source = sources[_LAYERS.index(layer)]
        document = registration.engine._document(source)
        hidden = _hidden_paths(registration, principal)
        non_key_hidden = [
            path for path in hidden
            if not any(path == _static_boundary(registration.engine.descriptor.root, p)
                       for p in registration.key_paths)
        ]
        if any(document.find(path) is not None for path in non_key_hidden):
            raise Forbidden("The layer contains inaccessible source data")
        key_paths = [
            path for path in (
                _static_boundary(registration.engine.descriptor.root, p)
                for p in registration.key_paths
            ) if document.find(path) is not None
        ]
        if key_paths and not is_admin:
            raise Forbidden("The layer contains inaccessible source data")
        redacted = bool(key_paths and not confirm_keys)
        if redacted:
            value = document.stored_value(document.root)
            source = json.dumps(_redact_keys(value, key_paths), ensure_ascii=False, indent=2)
        has_protected_secrets = any(
            document.find(path) is not None
            for path in _secret_boundaries(registration.engine.descriptor.root)
        )
        return {
            "document": document_id, "layer": layer,
            "revision": getattr(snapshot, layer).revision,
            "source": source, "redacted": redacted,
            "read_only": redacted or not principal.has("settings_write")
                         or (layer != "user" and not principal.has("settings_admin"))
                         or (layer == "private" and not principal.has("settings_edit_secret"))
                         or (has_protected_secrets and not principal.has("settings_edit_secret")),
        }

    def _registration(self, document_id: str) -> _LayerRegistration:
        """Return a registered composite document or raise a service error."""
        if not isinstance(document_id, str) or not document_id:
            raise BadRequest("document_id must be a non-empty string")
        registration = self._documents.get(document_id)
        if registration is None:
            raise NotFound("Unknown document")
        return registration

    def _read_layers(
        self, document_id: str, tenant: str | None, registration: _LayerRegistration,
    ) -> tuple[LayerSnapshots, list[str]]:
        """Check and decode a host's consistent layer snapshot."""
        snapshot = self.store.read_layers(document_id, tenant)
        if not isinstance(snapshot, LayerSnapshots):
            raise StorageError("Host store returned an invalid layer snapshot")
        entries = [getattr(snapshot, name) for name in _LAYERS]
        if any(not isinstance(entry, HostSnapshot) or not isinstance(entry.source, bytes) for entry in entries):
            raise StorageError("Host store returned an invalid layer snapshot")
        for entry in entries:
            HostedService._check_revision(entry.revision)
        try:
            sources = [entry.source.decode("utf-8") for entry in entries]
        except UnicodeDecodeError:
            raise StorageError("Host store returned invalid UTF-8 layer source") from None
        try:
            documents = [registration.engine._document(source) for source in sources]
        except PayloadTooLarge:
            raise
        except AisetError:
            raise StorageError("Host store returned invalid layer source") from None
        private = documents[2].stored_value(documents[2].root)
        if not _private_covered(private, registration.private_paths):
            raise StorageError("Private layer contains data outside the registered policy")
        return snapshot, sources

    def apply_operations(
        self, document_id: str, operations: Sequence[dict[str, Any]], *,
        expected_revision: str | None, principal: Principal,
        expected_descriptor_revision: str | None = None, tenant_id: str | None = None,
        confirm_keys: bool = False, dry_run: bool = False,
    ) -> LayerWriteResult:
        """Validate and atomically persist a single-layer batch of operations."""
        permission = "settings_validate" if dry_run else "settings_write"
        HostedService._require(principal, permission)
        registration = self._registration(document_id)
        tenant = _resolve_tenant(registration.per_principal, principal, tenant_id)
        if not isinstance(dry_run, bool):
            raise BadRequest("dry_run must be a boolean")
        if not isinstance(expected_descriptor_revision, str) or not expected_descriptor_revision:
            raise RevisionRequired("expected_descriptor_revision is required")
        if expected_descriptor_revision != registration.engine.descriptor.revision:
            raise RevisionConflict("The descriptor changed; re-read before saving")
        if not isinstance(confirm_keys, bool):
            raise BadRequest("confirm_keys must be a boolean")
        if confirm_keys and not (
            principal.has("settings_admin")
            and principal.has("settings_read_secret")
            and principal.has("settings_edit_secret")
        ):
            raise Forbidden("Administrator secret read and edit permissions are required")
        if not isinstance(expected_revision, str) or not expected_revision:
            raise RevisionRequired("expected_revision is required")
        if (
            not isinstance(operations, Sequence)
            or isinstance(operations, (str, bytes))
            or not operations
            or any(not isinstance(op, dict) for op in operations)
        ):
            raise BadRequest("A nonempty operation list is required")
        layers = {op.get("layer") for op in operations if isinstance(op.get("layer"), str)}
        if len(layers) != 1 or any(op.get("layer") not in _LAYERS for op in operations):
            raise BadRequest("A batch must address exactly one layer")
        layer = next(iter(layers))
        if layer != "user" and not principal.has("settings_admin"):
            raise Forbidden("Principal cannot write this layer")
        if layer == "private" and not principal.has("settings_edit_secret"):
            raise Forbidden("Principal cannot edit private data")
        for op in operations:
            kind = op.get("op")
            if kind not in ("set", "add", "remove", "drop", "move", "rename"):
                raise BadRequest("Unknown layered operation")
            path = op.get("path")
            if not isinstance(path, str):
                raise BadRequest("A non-root JSON pointer is required")
            tokens = parse_pointer(path, allow_append=kind == "add")
            if not tokens:
                raise BadRequest("A non-root JSON pointer is required")
            if kind in ("set", "add") and not isinstance(op.get("value_text"), str):
                raise BadRequest("value_text must be a string")
            authorization_path = format_pointer(tokens[:-1]) if tokens[-1] == "-" else path
            self._authorize_path(registration, layer, authorization_path, confirm_keys=confirm_keys)
            if kind == "move":
                source_path = op.get("from")
                if not isinstance(source_path, str) or not parse_pointer(source_path):
                    raise BadRequest("A non-root source pointer is required")
                self._authorize_path(registration, layer, source_path, confirm_keys=confirm_keys)
            if kind == "rename":
                new_key = op.get("to")
                if not isinstance(new_key, str) or not new_key:
                    raise BadRequest("rename requires a non-empty key")
                renamed = format_pointer(tokens[:-1] + [new_key])
                self._authorize_path(registration, layer, renamed, confirm_keys=confirm_keys)

        snapshot, sources = self._read_layers(document_id, tenant, registration)
        entries = [getattr(snapshot, name) for name in _LAYERS]
        revisions = {name: entry.revision for name, entry in zip(_LAYERS, entries)}
        if revisions[layer] != expected_revision:
            raise RevisionConflict("The selected layer changed; re-read before saving")
        index = _LAYERS.index(layer)
        candidate = sources[index]
        writable = registration.published_paths if layer != "user" else ()
        descriptor = registration.engine.descriptor
        operation_descriptor = copy.deepcopy(descriptor) if writable else descriptor
        for path in writable:
            node = node_at(operation_descriptor, path)
            if node is not None:
                _lift_read_only(node)
        for op in operations:
            before = registration.engine._document(candidate)
            kind, path = op["op"], op["path"]
            value = op.get("value_text")
            if kind == "move":
                Service._check_operation(operation_descriptor, before, op["from"], "move", None, principal)
                Service._check_operation(operation_descriptor, before, path, "move_index", None, principal)
                text = before.apply_move(op["from"], path)
            elif kind == "rename":
                Service._check_operation(operation_descriptor, before, path, kind, op["to"], principal)
                text = before.apply_rename(path, op["to"])
            else:
                Service._check_operation(operation_descriptor, before, path, kind, value, principal)
                if kind == "set":
                    text = before.apply_set(path, value)
                elif kind == "add":
                    text = before.apply_add(path, value)
                else:
                    text = before.apply_remove(path)
            after = registration.engine._document(text)
            _authorize_source_candidate(
                descriptor, before, after, principal, strict_read_only=True,
                writable_read_only=writable,
            )
            candidate = after.text
        return self._finish_write(
            document_id, tenant, registration, snapshot, sources, layer, candidate, dry_run=dry_run
        )

    def replace_source(
        self, document_id: str, layer: str, source: str, *,
        expected_revision: str | None, expected_descriptor_revision: str | None,
        principal: Principal, tenant_id: str | None = None, confirm_keys: bool = False,
    ) -> LayerWriteResult:
        """Validate and atomically replace an authorized layer's exact JSON5 source."""
        HostedService._require(principal, "settings_write")
        registration = self._registration(document_id)
        tenant = _resolve_tenant(registration.per_principal, principal, tenant_id)
        if layer not in _LAYERS:
            raise BadRequest("Unknown layer")
        if not isinstance(confirm_keys, bool):
            raise BadRequest("confirm_keys must be a boolean")
        if confirm_keys and not (
            principal.has("settings_admin")
            and principal.has("settings_read_secret")
            and principal.has("settings_edit_secret")
        ):
            raise Forbidden("Administrator secret read and edit permissions are required")
        if layer != "user" and not principal.has("settings_admin"):
            raise Forbidden("Principal cannot write this layer")
        if layer == "private" and not principal.has("settings_edit_secret"):
            raise Forbidden("Principal cannot edit private data")
        if not isinstance(expected_descriptor_revision, str) or not expected_descriptor_revision:
            raise RevisionRequired("expected_descriptor_revision is required")
        if expected_descriptor_revision != registration.engine.descriptor.revision:
            raise RevisionConflict("The descriptor changed; re-read before saving")
        if not isinstance(expected_revision, str) or not expected_revision:
            raise RevisionRequired("expected_revision is required")
        snapshot, sources = self._read_layers(document_id, tenant, registration)
        if getattr(snapshot, layer).revision != expected_revision:
            raise RevisionConflict("The selected layer changed; re-read before saving")
        before = registration.engine._document(sources[_LAYERS.index(layer)])
        after = registration.engine._document(source)
        self._authorize_root_source(
            registration, layer, before, after, principal, confirm_keys
        )
        changed = _candidate_changed_paths(before, after)
        for path in changed:
            if any(other.startswith(path + "/") for other in changed):
                continue
            if path:
                self._authorize_path(registration, layer, path, confirm_keys=confirm_keys)
        writable = registration.published_paths if layer != "user" else ()
        _authorize_source_candidate(
            registration.engine.descriptor, before, after, principal,
            strict_read_only=True, writable_read_only=writable,
        )
        return self._finish_write(
            document_id, tenant, registration, snapshot, sources, layer, after.text, dry_run=False
        )

    @staticmethod
    def _authorize_root_source(
        registration: _LayerRegistration, layer: str, before: Document, after: Document,
        principal: Principal, confirm_keys: bool,
    ) -> None:
        """Allow source replacement only when its whole layer is authorized."""
        if not principal.has("settings_edit_secret"):
            secrets = _secret_boundaries(registration.engine.descriptor.root)
            if any(before.find(path) is not None or after.find(path) is not None for path in secrets):
                raise Forbidden("The source contains protected secret data")
        if layer == "user":
            protected = registration.published_paths + registration.private_paths + registration.key_paths
            protected = tuple(
                _static_boundary(registration.engine.descriptor.root, p) for p in protected
            )
            if any(before.find(path) is not None or after.find(path) is not None for path in protected):
                raise Forbidden("The layer contains protected source data")
        else:
            paths = registration.published_paths if layer == "published" else registration.private_paths
            if not _private_covered(before.stored_value(before.root), paths) or not _private_covered(
                after.stored_value(after.root), paths
            ):
                raise Forbidden("The source exceeds the selected layer boundaries")
            if not confirm_keys:
                keys = tuple(
                    _static_boundary(registration.engine.descriptor.root, p)
                    for p in registration.key_paths
                )
                if any(before.find(path) is not None or after.find(path) is not None for path in keys):
                    raise Forbidden("The source requires explicit server-key confirmation")

    def _finish_write(
        self, document_id: str, tenant: str | None, registration: _LayerRegistration,
        snapshot: LayerSnapshots, sources: list[str], layer: str, candidate: str, *, dry_run: bool,
    ) -> LayerWriteResult:
        """Validate a candidate and either report a dry run or perform host CAS."""
        parsed = registration.engine._document(candidate)
        for path in (
            _static_boundary(registration.engine.descriptor.root, p)
            for p in registration.key_paths
        ):
            node = parsed.find(path)
            descriptor_node = node_at(registration.engine.descriptor, path)
            if node is not None and descriptor_node is not None:
                stored = parsed.stored_value(node)
                effective, _ = build_effective(stored, descriptor_node, registration.engine.resolver)
                if _contains_marker(stored) or _contains_marker(effective):
                    raise Forbidden("The redaction marker cannot be stored in a server key field")
        if layer == "private" and not _private_covered(
            parsed.stored_value(parsed.root), registration.private_paths
        ):
            raise Forbidden("Private source exceeds its registered policy")
        sources[_LAYERS.index(layer)] = candidate
        registration.engine.compose(sources)
        revisions = {name: getattr(snapshot, name).revision for name in _LAYERS}
        if dry_run:
            return LayerWriteResult(
                document_id, layer, revisions[layer], registration.engine.descriptor.revision,
                stored=False,
            )
        revision = self.store.write_layer(
            document_id, tenant, layer, candidate.encode("utf-8"),
            expected_revisions=revisions,
        )
        HostedService._check_committed_revision(revision)
        return LayerWriteResult(
            document_id, layer, revision, registration.engine.descriptor.revision
        )

    @staticmethod
    def _authorize_path(
        registration: _LayerRegistration, layer: str, path: str, *, confirm_keys: bool = False,
    ) -> None:
        """Refuse cross-layer or protected-subtree edits before reading data."""
        keys = (
            _static_boundary(registration.engine.descriptor.root, p)
            for p in registration.key_paths
        )
        if not confirm_keys and any(_overlaps(path, p) for p in keys):
            raise Forbidden("The path requires explicit server-key confirmation")
        published = registration.published_paths
        private = tuple(
            _static_boundary(registration.engine.descriptor.root, p)
            for p in registration.private_paths
        )
        if layer == "user":
            allowed = not any(_overlaps(path, boundary) for boundary in published + private)
        elif layer == "published":
            allowed = any(path == p or path.startswith(p + "/") for p in published)
            allowed = allowed and not any(_overlaps(path, p) for p in private)
        else:
            allowed = any(
                path == p or path.startswith(p + "/") for p in registration.private_paths
            )
        if not allowed:
            raise Forbidden("The path is not writable in the selected layer")

    @classmethod
    def _tree_capabilities(
        cls, node: dict[str, Any], registration: _LayerRegistration, principal: Principal,
    ) -> None:
        """Restrict tree editing capabilities to authorized single-layer paths."""
        path = node["path"]
        private = registration.private_paths
        published = registration.published_paths
        if any(path == p or path.startswith(p + "/") for p in private):
            layer = "private"
        elif any(path == p or path.startswith(p + "/") for p in published):
            layer = "published"
        else:
            layer = "user"
        caps = node["capabilities"]
        allowed = bool(path) and principal.has("settings_write")
        if layer != "user" and not principal.has("settings_admin"):
            allowed = False
        if layer == "private" and not principal.has("settings_edit_secret"):
            allowed = False
        descriptor_node = node_at(registration.engine.descriptor, path)
        if _has_secret(descriptor_node) and not principal.has("settings_edit_secret"):
            allowed = False
        if allowed:
            try:
                cls._authorize_path(registration, layer, path)
            except Forbidden:
                allowed = False
        for name in ("edit", "add", "remove", "reorder", "add_child", "remove_child"):
            caps[name] = bool(caps.get(name)) and allowed
        if allowed:
            node["layer"] = layer
        for child in node.get("children", []) + node.get("items", []):
            cls._tree_capabilities(child, registration, principal)
