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
