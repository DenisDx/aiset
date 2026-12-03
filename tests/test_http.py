"""HTTP adapter parity with the Python service (SPEC_service.md sections 10, 18)."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

import pytest

from aiset.httpd import create_app
from aiset.service import Principal
from tests.conftest import DEMO_CONFIG


class Client:
    """Minimal WSGI test client."""

    def __init__(self, app) -> None:
        self.app = app

    def raw(self, method: str, path: str, body: dict | None = None, query: str = "") -> tuple[int, dict, bytes]:
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": BytesIO(raw),
        }
        captured: dict = {}

        def start_response(status, headers):
            captured["status"] = int(status.split()[0])
            captured["headers"] = dict(headers)

        chunks = self.app(environ, start_response)
        return captured["status"], captured["headers"], b"".join(chunks)

    def request(self, method: str, path: str, body: dict | None = None, query: str = "") -> tuple[int, dict]:
        status, _, payload = self.raw(method, path, body=body, query=query)
        return status, json.loads(payload) if payload else {}

    def get(self, path, query=""):
        return self.request("GET", path, query=query)

    def post(self, path, body):
        return self.request("POST", path, body=body)


@pytest.fixture
def client(service) -> Client:
    return Client(create_app(service))


def revision_pair(service, principal):
    loaded = service.load("demo", principal=principal)
    return loaded.revision, loaded.descriptor_revision


def test_health(client):
    status, payload = client.get("/api/health")
    assert status == 200 and payload["ok"]


def test_create_route_returns_conflict_without_replacing_existing_bytes(tmp_path):
    from aiset.service import Service

    path = tmp_path / "new.json5"
    service = Service()
    registration = service.register(
        "new",
        path,
        '{descriptor_version:"1.0",root:{type:"object",children:{a:{type:"int"}}}}',
    )
    client = Client(create_app(service))
    request = {
        "document": "new",
        "source": "{a:1}",
        "expected_descriptor_revision": registration.descriptor.revision,
    }

    status, payload = client.post("/api/settings/document/create", request)
    assert status == 201 and payload["stored"] is True
    status, payload = client.post(
        "/api/settings/document/create", {**request, "source": "{a:2}"}
    )
    assert status == 409 and payload["error"]["code"] == "REVISION_CONFLICT"
    assert path.read_text(encoding="utf-8") == "{a:1}"


def test_assets_are_served_under_the_mount_prefix(client):
    """A host that mounts only the API still gets the editor assets."""
    status, headers, body = client.raw("GET", "/api/settings/assets/aiset.css")
    assert status == 200
    assert headers["Cache-Control"] == "no-cache, must-revalidate"
    assert body
    # The application-root path stays for hosts that mount the assets separately.
    root_status, _, _ = client.raw("GET", "/assets/aiset.css")
    assert root_status == 200


def test_document_validate_route(client):
    status, payload = client.post(
        "/api/settings/document/validate", {"document": "demo", "source": DEMO_CONFIG}
    )
    assert status == 200 and payload["valid"] is True

    status, payload = client.post(
        "/api/settings/document/validate", {"document": "demo", "source": "{ not_declared: 1 }"}
    )
    assert status == 200 and payload["valid"] is False
    assert any(issue["path"] == "/not_declared" for issue in payload["issues"])


def test_document_import_review_and_confirmation_routes(client, service):
    principal = Principal.demo()
    source_revision, descriptor_revision = revision_pair(service, principal)
    request = {
        "document": "demo",
        "source": "{enabled: false, future: 1}",
        "expected_revision": source_revision,
        "expected_descriptor_revision": descriptor_revision,
        "unknown_nodes": "keep",
    }
    status, review = client.post(
        "/api/settings/document/import/review", request
    )
    assert status == 200 and review["valid"]
    assert review["kept_undeclared"] == ["/future"]
    status, confirmed = client.post(
        "/api/settings/document/import/confirm",
        {**request, "review_digest": review["policy_digest"]},
    )
    assert status == 200 and confirmed["stored"] is True
    assert confirmed["import"]["kept_undeclared"] == ["/future"]


def test_list_documents(client):
    status, payload = client.get("/api/settings/documents")
    assert status == 200 and payload["documents"] == ["demo"]


def test_document_list_requires_read_permission(service):
    anon = Client(create_app(
        service, principal_resolver=lambda environ: Principal(id="anon", permissions=frozenset())
    ))
    status, payload = anon.get("/api/settings/documents")
    assert status == 403 and payload["error"]["code"] == "FORBIDDEN"


def test_document_list_can_be_made_public(service):
    anon = Client(create_app(
        service,
        public_documents=True,
        principal_resolver=lambda environ: Principal(id="anon", permissions=frozenset()),
    ))
    status, payload = anon.get("/api/settings/documents")
    assert status == 200 and payload["documents"] == ["demo"]


def test_descriptor_route(client):
    status, payload = client.get("/api/settings/descriptor", "document=demo&view=authorized")
    assert status == 200
    assert payload["descriptor"]["root"]["type"] == "object"
    assert payload["revision"].startswith("sha256:")


def test_value_route_matches_the_python_service(client, service, principal):
    status, payload = client.get(
        "/api/settings/value", "document=demo&path=/log_level&view=source"
    )
    assert status == 200
    direct = service.get("demo", "/log_level", principal=principal).to_dict()
    assert payload == direct


def test_value_route_reports_format_and_etag(client):
    status, payload = client.get("/api/settings/value", "document=demo&path=/title&view=source")
    assert payload["format"] == "json5-template" and len(payload["etag"]) == 64


def test_validate_route(client, service, principal):
    source, descriptor = revision_pair(service, principal)
    status, payload = client.post(
        "/api/settings/validate",
        {"document": "demo", "path": "/log_level", "value_text": '"nonsense"',
         "expected_revision": source, "expected_descriptor_revision": descriptor},
    )
    assert status == 200 and payload["valid"] is False and payload["issues"]
    assert payload["issues"][0]["line"]


def test_set_route(client, service, principal, demo_dir):
    source, descriptor = revision_pair(service, principal)
    status, payload = client.post(
        "/api/settings/value",
        {"document": "demo", "path": "/log_level", "value_text": '"debug"',
         "expected_revision": source, "expected_descriptor_revision": descriptor},
    )
    assert status == 200 and payload["stored"] is True
    assert payload["application"]["state"] == "applied"
    assert 'log_level: "debug"' in (demo_dir / "config.json5").read_text()


def test_stale_revision_returns_409(client, service, principal):
    source, descriptor = revision_pair(service, principal)
    status, payload = client.post(
        "/api/settings/value",
        {"document": "demo", "path": "/log_level", "value_text": '"debug"',
         "expected_revision": "sha256:stale", "expected_descriptor_revision": descriptor},
    )
    assert status == 409 and payload["error"]["code"] == "REVISION_CONFLICT"


def test_missing_revision_returns_428(client):
    status, payload = client.post(
        "/api/settings/value",
        {"document": "demo", "path": "/log_level", "value_text": '"debug"'},
    )
    assert status == 428 and payload["error"]["code"] == "REVISION_REQUIRED"


def test_validation_failure_returns_422(client, service, principal):
    source, descriptor = revision_pair(service, principal)
    status, payload = client.post(
        "/api/settings/value",
        {"document": "demo", "path": "/counters/fraction", "value_text": "9",
         "expected_revision": source, "expected_descriptor_revision": descriptor},
    )
    assert status == 422 and payload["error"]["code"] == "VALIDATION_ERROR"
    assert payload["error"]["issues"][0]["rule"] == "maximum"


def test_unknown_document_returns_404(client):
    status, payload = client.get("/api/settings/descriptor", "document=nope")
    assert status == 404 and payload["error"]["code"] == "NOT_FOUND"


def test_unknown_route_returns_404(client):
    status, payload = client.get("/api/settings/nope")
    assert status == 404


def test_load_and_load_lkg_routes(client, service, principal):
    status, payload = client.post("/api/settings/load", {"document": "demo"})
    assert status == 200 and payload["loaded"] == "file"
    status, payload = client.post("/api/settings/load/lkg", {"document": "demo"})
    assert status == 404 and payload["error"]["code"] == "NO_VALID_BACKUP"


def test_descriptor_validate_route(client):
    status, payload = client.post(
        "/api/settings/descriptor/validate",
        {"descriptor_source": "{ descriptor_version: '1.0', root: { type: 'object' } }"},
    )
    assert status == 200 and payload["valid"] is True
    status, payload = client.post(
        "/api/settings/descriptor/validate",
        {"descriptor_source": "{ descriptor_version: '1.0', root: { type: 'object', x_demo: 1 } }",
         "mode": "strict"},
    )
    assert payload["valid"] is False


def test_merge_route(client):
    status, payload = client.post(
        "/api/settings/merge",
        {"base": {"a": {"b": 1}, "keep": True}, "update": {"a": {"c": 2}}},
    )
    assert status == 200 and payload["merged"] == {"a": {"b": 1, "c": 2}, "keep": True}
    assert payload["prefer"] == "base", "the base decides unless the caller says otherwise"


def test_merge_route_accepts_update_priority(client):
    status, payload = client.post(
        "/api/settings/merge",
        {"base": {"a": 1, "keep": 2}, "update": {"a": 9}, "prefer": "update"},
    )
    assert status == 200 and payload["merged"] == {"a": 9, "keep": 2}
    assert payload["prefer"] == "update"

    status, payload = client.post(
        "/api/settings/merge", {"base": {}, "update": {}, "prefer": "whatever"}
    )
    assert status == 400 and payload["error"]["code"] == "BAD_REQUEST"


def test_empty_merge_preference_is_not_an_omitted_preference(client):
    """Default only an omitted preference, not an explicitly invalid one."""
    status, payload = client.post("/api/settings/merge", {"base": 1, "update": 2, "prefer": ""})
    assert status == 400 and payload["error"]["code"] == "BAD_REQUEST"


@pytest.mark.parametrize(("length", "code"), [
    ("invalid", "BAD_REQUEST"), ("6", "BAD_REQUEST"), ("100", "PAYLOAD_TOO_LARGE"),
])
def test_wsgi_reports_invalid_incomplete_or_oversized_body(service, length, code):
    """Return a structured failure and do not read an oversized body."""
    service.settings.limits.max_body_bytes = 8
    stream = BytesIO(b"{}")
    response = create_app(service)(
        {"CONTENT_LENGTH": length, "wsgi.input": stream, "REQUEST_METHOD": "POST",
         "PATH_INFO": "/api/settings/merge"}, lambda status, headers: None)
    assert json.loads(b"".join(response))["error"]["code"] == code
    if code == "PAYLOAD_TOO_LARGE":
        assert stream.tell() == 0


def test_secret_route_denies_readers(service):
    app = create_app(
        service,
        principal_resolver=lambda environ: Principal(
            id="reader", permissions=frozenset({"settings_read_source"})
        ),
    )
    client = Client(app)
    status, payload = client.get("/api/settings/value", "document=demo&path=/credentials&view=source")
    assert status == 403 and payload["error"]["code"] == "SECRET_ACCESS_DENIED"


def test_malformed_json_body_returns_400(client):
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/api/settings/value",
        "QUERY_STRING": "",
        "CONTENT_LENGTH": "5",
        "wsgi.input": BytesIO(b"{bad}"),
    }
    captured: dict = {}

    def start_response(status, headers):
        captured["status"] = int(status.split()[0])

    body = b"".join(client.app(environ, start_response))
    assert captured["status"] == 400
    assert json.loads(body)["error"]["code"] == "BAD_REQUEST"


def test_body_too_large_returns_413(service):
    service.settings.limits.max_body_bytes = 10
    client = Client(create_app(service))
    status, payload = client.post("/api/settings/value", {"document": "demo", "value_text": "x" * 100})
    assert status == 413 and payload["error"]["code"] == "PAYLOAD_TOO_LARGE"


def test_static_frontend_and_assets_are_served(service):
    client = Client(create_app(service, static_dir=Path("frontend")))
    environ = {"REQUEST_METHOD": "GET", "PATH_INFO": "/", "QUERY_STRING": "", "wsgi.input": BytesIO(b"")}
    captured: dict = {}

    def start_response(status, headers):
        captured["status"] = int(status.split()[0])
        captured["type"] = dict(headers).get("Content-Type")

    page = b"".join(client.app(environ, start_response))
    assert captured["status"] == 200 and "text/html" in captured["type"]
    assert b"aiset settings editor" in page

    environ["PATH_INFO"] = "/assets/aiset.js"
    start_response  # noqa: B018 - keep the reference readable
    script = b"".join(client.app(environ, start_response))
    assert b"renderNodeEditor" in script


def test_env_route_reports_presence_only(service, resolver, principal):
    resolver.dotenv["AISET_PRESENT"] = "value"
    client = Client(create_app(service))
    status, payload = client.post(
        "/api/settings/env", {"document": "demo", "names": ["AISET_PRESENT", "AISET_ABSENT"]}
    )
    assert status == 200
    assert payload["present"] == {"AISET_PRESENT": True, "AISET_ABSENT": False}
    assert "value" not in str(payload), "the route must never echo a value"

    status, payload = client.post("/api/settings/env", {"document": "demo", "names": "AISET_PRESENT"})
    assert status == 400 and payload["error"]["code"] == "BAD_REQUEST"


def test_unsupported_internal_error_is_sanitized(service):
    def broken(*args, **kwargs):
        raise RuntimeError("internal detail")

    service._state = broken  # type: ignore[method-assign]
    client = Client(create_app(service))
    status, payload = client.get("/api/settings/value", "document=demo&path=/title")
    assert status == 500
    assert payload["error"]["code"] == "INTERNAL_ERROR"
    assert "internal detail" not in json.dumps(payload)

def test_static_assets_are_never_served_stale(service):
    """A cached script or stylesheet looks exactly like a broken one."""
    client = Client(create_app(service, static_dir=Path("frontend")))
    environ = {
        "REQUEST_METHOD": "GET", "PATH_INFO": "/assets/aiset-tree.js",
        "QUERY_STRING": "", "wsgi.input": BytesIO(b""),
    }
    captured: dict = {}

    def start_response(status, headers):
        captured["status"] = int(status.split()[0])
        captured["headers"] = {key.lower(): value for key, value in headers}

    body = b"".join(client.app(environ, start_response))
    assert captured["status"] == 200
    assert captured["headers"]["cache-control"] == "no-cache, must-revalidate"
    assert captured["headers"]["last-modified"], "the asset must carry a validator"
    assert b"expandAll" in body


def test_document_doctor_reports_fixable_issues(client, demo_dir):
    """The route returns the same report the service builds, with fix classes."""
    target = demo_dir / "config.json5"
    target.write_text(
        DEMO_CONFIG.replace("http_port: ${AISET_DEMO_HTTP_PORT:-8383},", "http_port: 70000,"),
        encoding="utf-8",
    )
    status, payload = client.post("/api/settings/document/doctor", {"document": "demo"})
    assert status == 200
    assert payload["valid"] is False
    issue = next(item for item in payload["issues"] if item["path"] == "/http_port")
    assert issue["rule"] == "maximum"
    assert issue["fix"] == "clamp"
    assert payload["applied"] is False


def test_document_doctor_repairs_when_asked(client, demo_dir):
    target = demo_dir / "config.json5"
    target.write_text(
        DEMO_CONFIG.replace("http_port: ${AISET_DEMO_HTTP_PORT:-8383},", "http_port: 70000,"),
        encoding="utf-8",
    )
    status, payload = client.post(
        "/api/settings/document/doctor", {"document": "demo", "fix": ["clamp"]}
    )
    assert status == 200
    assert payload["applied"] is True and payload["valid"] is True
    assert "http_port: 65535" in target.read_text(encoding="utf-8")


def test_document_doctor_rejects_a_bad_fix_argument(client):
    status, payload = client.post(
        "/api/settings/document/doctor", {"document": "demo", "fix": 5}
    )
    assert status == 400 and payload["error"]["code"] == "BAD_REQUEST"


def test_tree_route_passes_the_locale_to_localized_text(tmp_path):
    from aiset.service import Service

    target = tmp_path / "i18n.json5"
    target.write_text("{ retries: 3 }\n", encoding="utf-8")
    descriptor = """
    { descriptor_version: "1.0", default_language: "en", root: { type: "object", children: {
        retries: { type: "int", description: { text: { en: "Retries", ru: "Повторы" } } } } } }
    """
    svc = Service()
    svc.register("i18n", target, descriptor)
    status, payload = Client(create_app(svc)).get(
        "/api/settings/tree", "document=i18n&locale=ru"
    )
    assert status == 200
    pending = [payload["node"]]
    while pending:
        node = pending.pop()
        if node["path"] == "/retries":
            assert node["field"]["description"] == "Повторы"
            return
        pending.extend(node.get("children", []))
    raise AssertionError("retries not found")


def test_http_tree_omits_mixed_secret_aggregate_markers(tmp_path):
    from aiset.service import Principal
    from tests.test_tree_and_operations import _secret_projection_service

    service = _secret_projection_service(tmp_path)
    reader = Principal(
        id="restricted-http",
        permissions=frozenset({"settings_read_source", "settings_read_effective"}),
    )
    client = Client(create_app(service, principal_resolver=lambda environ: reader))
    markers = (
        "SOURCE_SECRET",
        "INLINE_SECRET",
        "RESOLVED_SECRET",
        "DEFAULT_SECRET",
        "ROW_SOURCE_SECRET",
        "UNION_SOURCE_SECRET",
    )

    for view in ("source", "effective"):
        status, payload = client.get(
            "/api/settings/tree",
            f"document=secret-projection&view={view}",
        )
        assert status == 200
        serialized = json.dumps(payload, ensure_ascii=False)
        assert not any(marker in serialized for marker in markers)
        assert payload["node"]["access_denied"] is True
        assert payload["node"]["value_text"] is None

    admin_client = Client(create_app(service))
    status, admin = admin_client.get(
        "/api/settings/tree",
        "document=secret-projection&view=effective",
    )
    assert status == 200
    assert admin["node"]["effective"]["nested"]["templated"] == "RESOLVED_SECRET"
