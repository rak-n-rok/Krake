================
OpenAPI document
================

The Krake HTTP API is described by an OpenAPI 3.2.1 document. The document
matches the currently implemented routes and resource schemas.

The specification is stored in the source tree as
``krake/krake/api/openapi.yaml``. A running API also serves the same
document at ``GET /openapi.yaml``.

The description covers:

- core, infrastructure, Kubernetes, and OpenStack resources
- list operations and watch streams as ``application/x-ndjson``
- RFC 7807 problem responses
- the current metadata schema, including label maps, an empty list
  metadata object, and ``deleted`` as ``null`` or a timestamp

Schema changes such as replacing ``deleted`` or removing list metadata
are outside this document. They need a separate API change and migration.
