"""Host-owned opaque storage, tenant isolation and revision checks."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from aiset.errors import (
    Forbidden,
    NotFound,
    PayloadTooLarge,
    RevisionConflict,
    RevisionRequired,
    Unauthorized,
)
from aiset.hosted import HostSnapshot, HostedService
from aiset.service import Principal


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
