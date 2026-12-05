"""Host-owned opaque and layered storage, authorization and revision checks."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from aiset.errors import (
    BadRequest,
    Forbidden,
    NotFound,
    PayloadTooLarge,
    RevisionConflict,
    RevisionRequired,
    StorageError,
    Unauthorized,
    ValidationError,
)
from aiset.hosted import HostSnapshot, HostedService, LayeredService, LayerSnapshots
from aiset.resolver import Resolver
from aiset.service import Principal, SourceService


class MemoryHost:
    """Test host with exclusive creation and atomic revision comparison."""

    def __init__(self):
        self.documents = {}
        self.sequence = 0

    def read(self, document_id, tenant_id):
        try:
            return self.documents[(document_id, tenant_id)]
        except KeyError as exc:
            raise NotFound("Document does not exist") from exc

    def write(self, document_id, tenant_id, source, *, expected_revision):
        if self.read(document_id, tenant_id).revision != expected_revision:
            raise RevisionConflict("Revision changed")
        return self._put(document_id, tenant_id, source)

    def create(self, document_id, tenant_id, source):
        if (document_id, tenant_id) in self.documents:
            raise RevisionConflict("Document already exists")
        return self._put(document_id, tenant_id, source)

    def _put(self, document_id, tenant_id, source):
        self.sequence += 1
        revision = str(self.sequence)
        self.documents[(document_id, tenant_id)] = HostSnapshot(source, revision)
        return revision


def _service():
    host = MemoryHost()
    service = HostedService(host)
    service.register("vault", opaque=True, per_principal=True, max_bytes=8)
    return service, host


def test_opaque_bytes_are_not_parsed_and_writes_use_host_cas():
    service, _ = _service()
    principal = Principal(id="alice", tenant_id="alice")
    source = b"\xff\x00{not-json"
    with pytest.raises(PayloadTooLarge):
        service.create("vault", source, principal=principal)
    source = b"\xff\x00{bad"
    created = service.create("vault", source, principal=principal)
    assert service.capabilities("vault", principal=principal)["validation_authority"] == "none"
    assert service.load("vault", principal=principal).source == source
    saved = service.set("vault", b"\x00\xfe", expected_revision=created.revision, principal=principal)
    assert saved.source == b"\x00\xfe"
    with pytest.raises(RevisionConflict):
        service.set("vault", b"stale", expected_revision=created.revision, principal=principal)
    assert service.load("vault", principal=principal).source == b"\x00\xfe"
    with pytest.raises(RevisionConflict):
        service.create("vault", b"replace", principal=principal)
    with pytest.raises(RevisionRequired):
        service.set("vault", b"x", expected_revision="", principal=principal)


def test_tenant_isolation_and_explicit_administrator_target():
    service, _ = _service()
    alice = Principal(id="alice", tenant_id="alice")
    bob = Principal(id="bob", tenant_id="bob")
    admin = Principal(
        id="admin",
        permissions=frozenset({"settings_read_source", "settings_write", "settings_admin"}),
    )
    service.create("vault", b"alice", principal=alice)
    service.create("vault", b"bob", principal=bob)
    assert service.load("vault", principal=alice).source == b"alice"
    assert service.load("vault", principal=bob).source == b"bob"
    with pytest.raises(Forbidden):
        service.load("vault", principal=alice, tenant_id="bob")
    with pytest.raises(Unauthorized):
        service.load("vault", principal=admin)
    assert service.load("vault", principal=admin, tenant_id="bob").source == b"bob"


def test_opaque_permissions_and_host_limit_apply_before_writing():
    service, host = _service()
    writer = Principal(id="writer", tenant_id="a", permissions=frozenset({"settings_write"}))
    with pytest.raises(PayloadTooLarge):
        service.create("vault", b"123456789", principal=writer)
    assert host.documents == {}
    with pytest.raises(Forbidden):
        service.load("vault", principal=writer)
    with pytest.raises(Unauthorized):
        service.create("vault", b"x", principal=Principal(id="missing"))
    assert service.create("vault", b"12345678", principal=writer).source == b"12345678"


def test_host_report_without_revision_is_not_reported_as_uncommitted():
    """A malformed host receipt must not imply that persistence did not happen."""
    from aiset.errors import StorageError

    class InvalidReceiptHost(MemoryHost):
        def create(self, document_id, tenant_id, source):
            super().create(document_id, tenant_id, source)
            return ""

    host = InvalidReceiptHost()
    service = HostedService(host)
    service.register("vault", opaque=True, per_principal=True, max_bytes=8)
    principal = Principal(id="alice", tenant_id="alice")
    with pytest.raises(StorageError, match="may have committed"):
        service.create("vault", b"x", principal=principal)
    assert host.read("vault", "alice").source == b"x"


def test_concurrent_writes_forward_the_same_revision_to_the_host():
    """Two competing writes have exactly one successful host CAS."""

    class ConcurrentHost(MemoryHost):
        def __init__(self):
            super().__init__()
            self.barrier = threading.Barrier(2)
            self.lock = threading.Lock()

        def write(self, document_id, tenant_id, source, *, expected_revision):
            self.barrier.wait(timeout=5)
            with self.lock:
                return super().write(
                    document_id, tenant_id, source, expected_revision=expected_revision
                )

    host = ConcurrentHost()
    service = HostedService(host)
    service.register("vault", opaque=True, per_principal=True, max_bytes=8)
    principal = Principal(id="alice", tenant_id="alice")
    revision = service.create("vault", b"initial", principal=principal).revision

    def write(source):
        try:
            return service.set("vault", source, expected_revision=revision, principal=principal)
        except RevisionConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, (b"first", b"second")))
    assert sum(result is not None for result in results) == 1
    assert service.load("vault", principal=principal).source in (b"first", b"second")


class LayerMemoryHost:
    """Test store with one atomic snapshot and all-layer compare-and-swap."""

    def __init__(self):
        self.docs = {}
        self.writes = 0
        self.before_write = None

    def seed(self, tenant):
        self.docs[tenant] = LayerSnapshots(
            HostSnapshot(b'// user\n{local:"old"}', "u1"),
            HostSnapshot(b'{published:{value:"initial",locked:"fixed"}}', "p1"),
            HostSnapshot(b'{private:{key:"secret"}}', "s1"),
        )

    def read_layers(self, document_id, tenant_id):
        return self.docs[tenant_id]

    def write_layer(self, document_id, tenant_id, layer, source, *, expected_revisions):
        if self.before_write:
            self.before_write(tenant_id)
        current = self.docs[tenant_id]
        if any(getattr(current, name).revision != rev for name, rev in expected_revisions.items()):
            raise RevisionConflict("A captured layer changed")
        values = {name: getattr(current, name) for name in ("user", "published", "private")}
        self.writes += 1
        revision = f"new{self.writes}"
        values[layer] = HostSnapshot(source, revision)
        self.docs[tenant_id] = LayerSnapshots(**values)
        return revision


def _layer_service():
    descriptor = (
        '{descriptor_version:"1.0",root:{type:"object",children:{'
        'local:{type:"string",required:true},'
        'published:{type:"object",read_only:true,children:{'
        'value:{type:"string"},locked:{type:"string",read_only:true}}},'
        'private:{type:"object",secret:true,children:{key:{type:"string"}}}}}}'
    )
    engine = SourceService(descriptor, resolver=Resolver(overrides={}, dotenv={}, environ={}))
    host = LayerMemoryHost()
    host.seed("alice")
    host.seed("bob")
    service = LayeredService(host)
    service.register(
        "shared", engine, published_paths=["/published"],
        private_paths=["/private"], key_paths=["/private/key"],
    )
    user = Principal(id="alice", tenant_id="alice")
    admin = Principal(
        id="admin", permissions=Principal.demo().permissions | {"settings_admin"}
    )
    return service, host, user, admin


def _layer_set(layer, path, value):
    """Build a single source-preserving layered set operation."""
    return {"layer": layer, "op": "set", "path": path, "value_text": value}


def _apply_layer(service, document, operations, **kwargs):
    """Apply a test operation with the current descriptor revision."""
    kwargs.setdefault(
        "expected_descriptor_revision",
        service.descriptor(document, principal=Principal.demo())["revision"],
    )
    return service.apply_operations(document, operations, **kwargs)


def test_layered_write_checks_current_snapshot_not_old_published_revision():
    """A prior published update does not invalidate the user's own revision."""
    service, host, user, _ = _layer_service()
    old = host.docs["alice"]
    host.docs["alice"] = LayerSnapshots(
        old.user, HostSnapshot(b'{published:{value:"changed"}}', "p2"), old.private
    )
    result = _apply_layer(service,
        "shared", [_layer_set("user", "/local", '"new"')],
        expected_revision="u1", principal=user,
    )
    assert result.revision == "new1"
    assert host.docs["alice"].user.source == b'// user\n{local:"new"}'
    assert host.docs["bob"].user.source == b'// user\n{local:"old"}'


def test_layered_write_rejects_snapshot_races_and_mixed_batches_without_writing():
    """A concurrent layer change or mixed-layer batch cannot commit."""
    service, host, user, admin = _layer_service()

    def race(tenant):
        current = host.docs[tenant]
        host.docs[tenant] = LayerSnapshots(
            current.user, current.published, HostSnapshot(b'{private:{key:"other"}}', "s2")
        )

    host.before_write = race
    with pytest.raises(RevisionConflict):
        _apply_layer(service,
            "shared", [_layer_set("user", "/local", '"new"')],
            expected_revision="u1", principal=user,
        )
    assert host.writes == 0
    assert host.docs["alice"].user.revision == "u1"
    with pytest.raises(BadRequest, match="exactly one layer"):
        _apply_layer(service,
            "shared", [_layer_set("user", "/local", '"x"'),
                       _layer_set("published", "/published/value", '"y"')],
            expected_revision="u1", principal=admin, tenant_id="alice",
        )
    assert host.writes == 0


def test_layered_permissions_admin_overrides_and_redaction_marker():
    """Only administrators change protected layers; key redactions cannot be saved."""
    service, host, user, admin = _layer_service()
    with pytest.raises(Forbidden):
        _apply_layer(service,
            "shared", [_layer_set("user", "/published/value", '"x"')],
            expected_revision="u1", principal=user,
        )
    with pytest.raises(Forbidden):
        _apply_layer(service,
            "shared", [_layer_set("private", "/private/key", '"x"')],
            expected_revision="s1", principal=user,
        )
    result = _apply_layer(service,
        "shared", [_layer_set("published", "/published/value", '"new"')],
        expected_revision="p1", principal=admin, tenant_id="alice",
    )
    assert result.revision == "new1"
    with pytest.raises(Forbidden):
        _apply_layer(service,
            "shared", [_layer_set("published", "/published/locked", '"change"')],
            expected_revision=result.revision, principal=admin, tenant_id="alice",
        )
    with pytest.raises(Forbidden, match="redaction marker"):
        _apply_layer(service,
            "shared", [_layer_set("private", "/private/key", '"REDACTED"')],
            expected_revision="s1", principal=admin, tenant_id="alice", confirm_keys=True,
        )
    with pytest.raises(Forbidden, match="confirmation"):
        _apply_layer(service,
            "shared", [_layer_set("private", "/private/key", '"new"')],
            expected_revision="s1", principal=admin, tenant_id="alice",
        )
    assert host.writes == 1


def test_layered_batch_validates_whole_candidate_and_rejects_unsupported_operations():
    """Invalid candidates and unknown operation kinds never reach persistence."""
    service, host, user, _ = _layer_service()
    with pytest.raises(ValidationError):
        _apply_layer(service,
            "shared", [_layer_set("user", "/local", "5")],
            expected_revision="u1", principal=user,
        )
    with pytest.raises(BadRequest, match="Unknown layered operation"):
        _apply_layer(service,
            "shared", [{"layer": "user", "op": "copy", "path": "/local"}],
            expected_revision="u1", principal=user,
        )
    assert host.writes == 0


def test_layered_structural_operations_preserve_existing_editor_behavior():
    """A same-layer batch supports add, move, remove and rename atomically."""
    descriptor = (
        '{descriptor_version:"1.0",root:{type:"object",children:{'
        'items:{type:"array",children:{type:"string"}},'
        'map:{type:"object",additional_children:{type:"int"}},'
        'private:{type:"object",secret:true,children:{key:{type:"string"}}}}}}'
    )
    engine = SourceService(descriptor, resolver=Resolver(overrides={}, dotenv={}, environ={}))
    host = LayerMemoryHost()
    host.docs["alice"] = LayerSnapshots(
        HostSnapshot(b'// keep\n{items:["a","b"], map:{first:1}}', "u1"),
        HostSnapshot(b'{}', "p1"),
        HostSnapshot(b'{private:{key:"secret"}}', "s1"),
    )
    service = LayeredService(host)
    service.register(
        "shared", engine, published_paths=[], private_paths=["/private"],
        key_paths=["/private/key"],
    )
    user = Principal(id="alice", tenant_id="alice")
    operations = [
        {"layer": "user", "op": "add", "path": "/items/-", "value_text": '"c"'},
        {"layer": "user", "op": "move", "from": "/items/2", "path": "/items/0"},
        {"layer": "user", "op": "remove", "path": "/items/1"},
        {"layer": "user", "op": "rename", "path": "/map/first", "to": "second"},
    ]
    result = _apply_layer(service, "shared", operations, expected_revision="u1", principal=user)
    assert result.stored and host.writes == 1
    assert host.docs["alice"].user.source.startswith(b"// keep")
    assert service.load("shared", principal=user)["effective"] == {
        "items": ["c", "b"], "map": {"second": 1}
    }


def test_layered_dry_run_and_stale_descriptor_do_not_write():
    """Validation is non-writing and checks the descriptor revision."""
    service, host, user, _ = _layer_service()
    operation = [_layer_set("user", "/local", '"new"')]
    result = _apply_layer(
        service, "shared", operation, expected_revision="u1", principal=user, dry_run=True
    )
    assert not result.stored and host.writes == 0
    with pytest.raises(RevisionConflict):
        _apply_layer(
            service, "shared", operation, expected_revision="u1", principal=user,
            expected_descriptor_revision="stale",
        )
    assert host.writes == 0


def test_unclassified_private_data_fails_closed():
    """The host cannot accidentally expose private values omitted from its policy."""
    service, host, user, _ = _layer_service()
    current = host.docs["alice"]
    host.docs["alice"] = LayerSnapshots(
        current.user, current.published,
        HostSnapshot(b'{local:"private-sentinel",private:{key:"secret"}}', "s1"),
    )
    with pytest.raises(StorageError, match="outside the registered policy") as exc:
        service.load("shared", principal=user)
    assert "private-sentinel" not in str(exc.value)
    with pytest.raises(StorageError):
        _apply_layer(
            service, "shared", [_layer_set("user", "/local", '"new"')],
            expected_revision="u1", principal=user,
        )
    assert host.writes == 0


def test_layered_views_hide_private_nodes_and_server_keys():
    """Private values and paths never enter the ordinary user's views."""
    service, _, user, admin = _layer_service()
    user_value = service.load("shared", principal=user)
    user_descriptor = service.descriptor("shared", principal=user)
    assert user_value["effective"] == {
        "local": "old", "published": {"value": "initial", "locked": "fixed"}
    }
    assert "private" not in json.dumps((user_value, user_descriptor))
    assert "secret" not in json.dumps(user_value)
    assert user_descriptor["root"]["children"]["published"]["read_only"] is True
    admin_descriptor = service.descriptor("shared", principal=admin)
    assert admin_descriptor["root"]["children"]["published"]["read_only"] is False
    assert admin_descriptor["root"]["children"]["published"]["children"]["locked"]["read_only"] is True
    admin_value = service.load("shared", principal=admin, tenant_id="alice")
    assert admin_value["effective"]["private"] == {}
    assert "secret" not in json.dumps(admin_value)
    assert "key" not in json.dumps(admin_descriptor)


def test_layered_private_metadata_and_dynamic_subtrees_are_not_disclosed():
    """Mixed aggregate metadata and dynamic containers cannot leak hidden nodes."""
    descriptor = (
        '{descriptor_version:"1.0",root:{type:"object",'
        'default:{items:[{hidden:"do-not-expose"}]},children:{'
        'items:{type:"array",children:{type:"object",children:{'
        'visible:{type:"string"},hidden:{type:"string"}}}}}}}'
    )
    engine = SourceService(descriptor, resolver=Resolver(overrides={}, dotenv={}, environ={}))
    host = LayerMemoryHost()
    host.docs["alice"] = LayerSnapshots(
        HostSnapshot(b'{items:[{visible:"yes",hidden:"secret-value"}]}', "u1"),
        HostSnapshot(b'{}', "p1"), HostSnapshot(b'{}', "s1"),
    )
    service = LayeredService(host)
    service.register(
        "shared", engine, published_paths=[], private_paths=["/items/0/hidden"],
        key_paths=[],
    )
    user = Principal(id="alice", tenant_id="alice")
    payload = (service.load("shared", principal=user), service.descriptor("shared", principal=user))
    assert "hidden" not in json.dumps(payload)
    assert "secret-value" not in json.dumps(payload)
    assert "do-not-expose" not in json.dumps(payload)
    with pytest.raises(Forbidden):
        _apply_layer(
            service, "shared", [_layer_set("user", "/items/0/visible", '"changed"')],
            expected_revision="u1", principal=user,
        )


def test_layered_tree_contains_only_projected_values():
    """The composed tree contains neither private nodes nor server keys."""
    service, host, user, admin = _layer_service()
    current = host.docs["alice"]
    host.docs["alice"] = LayerSnapshots(
        current.user, current.published,
        HostSnapshot(b'{private:{key:"private-secret-sentinel"}}', "s1"),
    )
    tree = service.tree("shared", principal=user)
    assert tree["composed"] is True
    assert "not an exact source" in tree["warning"]
    assert "private" not in json.dumps(tree)
    assert "private-secret-sentinel" not in json.dumps(tree)
    assert {node["path"] for node in tree["node"]["children"]} == {"/local", "/published"}
    admin_tree = service.tree("shared", principal=admin, tenant_id="alice")
    assert "private-secret-sentinel" not in json.dumps(admin_tree)
    assert "/private/key" not in json.dumps(admin_tree)
    assert admin_tree["layer_revisions"]["private"] == "s1"
    assert "private" not in tree["layer_revisions"]


def test_layer_source_requires_admin_confirmation_to_disclose_server_keys():
    """Redacted source is explicitly read-only; confirmed original retains comments."""
    service, host, user, admin = _layer_service()
    current = host.docs["alice"]
    host.docs["alice"] = LayerSnapshots(
        current.user, current.published,
        HostSnapshot(b'// private comment\n{private:{key:"secret"}}', "s1"),
    )
    with pytest.raises(Forbidden):
        service.source("shared", "private", principal=user)
    with pytest.raises(Forbidden):
        service.source("shared", "private", principal=user, confirm_keys=True)
    redacted = service.source("shared", "private", principal=admin, tenant_id="alice")
    assert redacted["read_only"] is True and redacted["redacted"] is True
    assert "secret" not in redacted["source"] and "REDACTED" in redacted["source"]
    original = service.source(
        "shared", "private", principal=admin, tenant_id="alice", confirm_keys=True
    )
    assert original["source"] == '// private comment\n{private:{key:"secret"}}'
    assert original["read_only"] is False
    assert service.source("shared", "user", principal=user)["source"].startswith("// user")
    read_only_admin = Principal(
        id="admin", permissions=frozenset({
            "settings_admin", "settings_read_source", "settings_read_secret", "settings_write"
        })
    )
    confirmed = service.source(
        "shared", "private", principal=read_only_admin, tenant_id="alice", confirm_keys=True
    )
    assert confirmed["read_only"] is True
    with pytest.raises(Forbidden):
        _apply_layer(
            service, "shared", [_layer_set("private", "/private/key", '"new"')],
            expected_revision="s1", principal=read_only_admin, tenant_id="alice", confirm_keys=True,
        )


def test_replace_layer_source_preserves_comments_and_checks_all_revisions():
    """Source replacement persists exact authorized text and uses all-layer CAS."""
    service, host, user, _ = _layer_service()
    revision = service.descriptor("shared", principal=user)["revision"]
    source = '// new comment\n{local:"new"}\n'
    result = service.replace_source(
        "shared", "user", source, principal=user, expected_revision="u1",
        expected_descriptor_revision=revision,
    )
    assert host.docs["alice"].user.source.decode() == source
    with pytest.raises(RevisionConflict):
        service.replace_source(
            "shared", "user", source, principal=user, expected_revision="u1",
            expected_descriptor_revision=revision,
        )
    def race(tenant):
        current = host.docs[tenant]
        host.docs[tenant] = LayerSnapshots(
            current.user, HostSnapshot(current.published.source, "p2"), current.private
        )
    host.before_write = race
    with pytest.raises(RevisionConflict):
        service.replace_source(
            "shared", "user", '// other\n{local:"new"}', principal=user,
            expected_revision=result.revision, expected_descriptor_revision=revision,
        )
    assert host.writes == 1


def test_replace_source_rejects_protected_changes_and_unconfirmed_keys():
    """Raw sources cannot cross layer boundaries or bypass key confirmation."""
    service, host, user, admin = _layer_service()
    rev = service.descriptor("shared", principal=user)["revision"]
    def replace(layer, text, actor, expected, **kwargs):
        return service.replace_source(
            "shared", layer, text, principal=actor, expected_revision=expected,
            expected_descriptor_revision=rev, **kwargs,
        )
    with pytest.raises(Forbidden):
        replace("user", '{local:"new",published:{value:"x"}}', user, "u1")
    with pytest.raises(Forbidden):
        replace("published", '{published:{value:"x",locked:"changed"}}', admin, "p1",
                tenant_id="alice")
    with pytest.raises(Forbidden, match="confirmation"):
        replace("private", '// changed\n{private:{key:"secret"}}', admin, "s1",
                tenant_id="alice")
    redacted = service.source("shared", "private", principal=admin, tenant_id="alice")
    with pytest.raises(Forbidden, match="redaction marker"):
        replace("private", redacted["source"], admin, "s1", tenant_id="alice",
                confirm_keys=True)
    replace("private", '// retained\n{private:{key:"new"}}', admin, "s1",
            tenant_id="alice", confirm_keys=True)
    assert host.docs["alice"].private.source == b'// retained\n{private:{key:"new"}}'
    assert host.writes == 1


@pytest.mark.parametrize("value", ['${KEY:-REDACTED}', '"${KEY:-REDACTED}"'])
def test_redaction_marker_cannot_be_stored_as_template_fallback(value):
    """A marker inside a key template is not an allowed original."""
    service, host, _, admin = _layer_service()
    with pytest.raises(Forbidden, match="redaction marker"):
        _apply_layer(
            service, "shared", [_layer_set("private", "/private/key", value)],
            expected_revision="s1", principal=admin, tenant_id="alice", confirm_keys=True,
        )
    assert host.writes == 0


def test_composed_tree_does_not_edit_resolved_template_as_original():
    """A tree value derived from a template must be edited in its real source."""
    service, host, user, _ = _layer_service()
    service._documents["shared"].engine.resolver.overrides["VALUE"] = "resolved"
    service._documents["shared"].engine.descriptor.root.children["local"].env_allowed = True
    current = host.docs["alice"]
    host.docs["alice"] = LayerSnapshots(
        HostSnapshot(b'{local:${VALUE}}', "u1"), current.published, current.private
    )
    tree = service.tree("shared", principal=user)
    local = next(child for child in tree["node"]["children"] if child["path"] == "/local")
    assert local["value_text"] == '"resolved"'
    assert local["capabilities"]["edit"] is False
    assert service.source("shared", "user", principal=user)["source"] == '{local:${VALUE}}'
