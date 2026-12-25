"""Hosted query boundaries."""

from pathlib import Path


def test_query_inventory_matches_catalogue_and_openapi() -> None:
    from vitruvio.runtime.operation_catalogue import operations
    from vitruvio.server.query import app

    inventory = Path(__file__).resolve().parents[3] / "REMOTE_OPERATIONS.md"
    rows = [line.strip("| ").split(" | ") for line in inventory.read_text().splitlines() if line.startswith("| ")][1:]
    assert [row[:-1] for row in rows] == [
        [f"{d.class_name}.{o.name}", str(o.remote), str(o.mutates), str(o.capability), str(o.result)]
        for d, o in operations()
    ]
    routes = {row[-1] for row in rows if row[-1].startswith("/")}
    assert routes == {"/v1/search", "/v1/explain", "/v1/brain/state", "/v1/blocks/resolve"}
    assert all(row[1:3] == ["exposed", "False"] for row in rows if row[-1] in routes)
    paths = app.openapi()["paths"]
    assert {path: set(methods) for path, methods in paths.items() if not path.startswith("/health/")} == {
        path: {"post"} for path in routes
    }
    from fastapi.routing import APIRoute

    assert sorted((row[0], row[-1]) for row in rows if row[-1] in routes) == [
        ("InspectionOps.resolve", "/v1/blocks/resolve"),
        ("LifecycleOps.state", "/v1/brain/state"),
        ("RetrievalOps.explain", "/v1/explain"),
        ("RetrievalOps.search", "/v1/search"),
    ]
    for row in rows:
        if row[-1] not in routes:
            assert row[-1].startswith(
                ("Excluded —", "Local only —", "Administrative —", "Structural —", "Deferred read —")
            )
    registered = [
        (route.path, method)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in (route.methods or set())
    ]
    assert sorted(registered) == sorted(
        [("/health/live", "GET"), ("/health/ready", "GET"), *((path, "POST") for path in routes)]
    )
