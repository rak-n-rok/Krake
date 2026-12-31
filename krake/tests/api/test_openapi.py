"""Tests for the OpenAPI document and the endpoint that serves it."""

from pathlib import Path

import yaml

from krake.api.app import create_app


SPEC_PATH = Path(__file__).resolve().parents[2] / "krake" / "api" / "openapi.yaml"


def load_spec():
    """Load the OpenAPI document from the source tree."""
    return yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))


def iter_refs(node):
    """Yield every ``$ref`` value found in a nested OpenAPI document."""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if ref:
            yield ref
        for value in node.values():
            yield from iter_refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from iter_refs(item)


def resolve_ref(spec, ref):
    """Return the node addressed by an internal ``$ref``, or fail if it is missing."""
    assert ref.startswith("#/"), ref
    node = spec
    for part in ref[2:].split("/"):
        node = node[part]
    return node


async def test_openapi_endpoint(aiohttp_client, no_db_config):
    """Serve the OpenAPI document at ``GET /openapi.yaml``.

    The response must be YAML and match the document stored in the source
    tree. Current paths such as global metrics and Kubernetes applications
    must be present.
    """
    client = await aiohttp_client(create_app(config=no_db_config))
    resp = await client.get("/openapi.yaml")

    assert resp.status == 200
    assert resp.content_type == "application/yaml"

    served = yaml.safe_load(await resp.text())
    stored = load_spec()
    assert served == stored
    assert served["info"]["title"] == "Krake API"
    assert "/core/globalmetrics" in served["paths"]
    assert "/kubernetes/namespaces/{namespace}/applications" in served["paths"]


def test_openapi_refs_resolve():
    """Every internal ``$ref`` in the OpenAPI document must resolve."""
    spec = load_spec()
    for ref in iter_refs(spec):
        resolve_ref(spec, ref)


def test_openapi_documents_current_resource_schema():
    """Document the resource schema currently serialized by the API.

    Labels and static metrics are maps. ``deleted`` is a date-time or null.
    List metadata is an empty object.
    """
    spec = load_spec()
    metadata = spec["components"]["schemas"]["Metadata"]["properties"]
    list_metadata = spec["components"]["schemas"]["ListMetadata"]
    static_metrics = spec["components"]["schemas"]["StaticSpec"]["properties"][
        "metrics"
    ]

    assert metadata["labels"]["type"] == "object"
    assert metadata["labels"]["additionalProperties"]["type"] == "string"
    assert metadata["deleted"]["type"] == ["string", "null"]
    assert metadata["deleted"]["format"] == "date-time"
    assert list_metadata["type"] == "object"
    assert list_metadata.get("properties") in ({}, None)
    assert static_metrics["type"] == "object"
    assert static_metrics["additionalProperties"]["type"] == "number"


def test_openapi_documents_watch_streams():
    """List operations document watch streams as NDJSON ``WatchEvent`` items."""
    spec = load_spec()
    watch = spec["paths"]["/kubernetes/namespaces/{namespace}/applications"][
        "get"
    ]["responses"]["200"]
    ndjson = watch["content"]["application/x-ndjson"]
    item_schema = ndjson.get("itemSchema") or ndjson.get("schema")

    assert item_schema["$ref"] == "#/components/schemas/WatchEvent"


def test_openapi_covers_api_routes(no_db_config):
    """Every HTTP route of the running API must appear in the OpenAPI paths."""
    app = create_app(config=no_db_config)
    spec = load_spec()

    documented = {
        (method.upper(), path)
        for path, operations in spec["paths"].items()
        for method in operations
        if method in {"get", "put", "post", "delete", "patch"}
    }

    missing = []
    for route in app.router.routes():
        method = route.method
        if method in {"HEAD", "OPTIONS", "*"}:
            continue
        path = route.resource.canonical
        if (method, path) not in documented:
            missing.append((method, path))

    assert missing == []
