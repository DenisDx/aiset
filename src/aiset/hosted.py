"""Host-owned storage for registered documents.

The host implements persistence and atomic revision checks; this module never
opens a file or connects to a database.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .errors import (
    BadRequest,
    Forbidden,
    NotFound,
    PayloadTooLarge,
    RevisionRequired,
    StorageError,
    Unauthorized,
    UnsupportedCapability,
)
from .service import Principal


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
        if principal is None:
            raise Unauthorized("A principal is required")
        if not registration.per_principal:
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
