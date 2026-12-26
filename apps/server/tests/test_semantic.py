"""CPU integration against immutable model weights in a disposable registry."""

import asyncio
import hashlib
import json
import os
from io import BytesIO

import pytest

from vitruvio.ingest.evidence import Evidence
from vitruvio.runtime.media import commit_rendition
from vitruvio.server import brain, query
from vitruvio.server.models import BrainConfig, BrainRef, SearchRequest


@pytest.mark.skipif("E5_SNAPSHOT" not in os.environ, reason="requires the CPU model job")
async def test_semantic_parity(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("VITRUVIO_SERVER_INSECURE_LOCAL", "1")
    monkeypatch.setenv("VITRUVIO_SERVER_LOCAL_REGISTRY", str(registry))
    profile = {
        "text": {
            "provider": "local-st",
            "model": "intfloat/multilingual-e5-base",
            "device": "cpu",
            "dims": 768,
            "runtime_model": os.environ["E5_SNAPSHOT"],
            "revision": os.environ["E5_REVISION"],
        }
    }
    ref = BrainRef(repository="example/parity", tag="v1")
    source = brain.make_service(
        tmp_path / "source", ref, BrainConfig(embedding=profile, planner={"objective_lambda": 0.0}), assisted_by=[]
    )

    def publish():
        source.init(write_config=False)
        for i, text in enumerate(("orbital telescope", "lunar spacecraft", "marine currents", "forest ecology")):
            raw = f"fixture-{i}".encode()
            registered = source.register(
                Evidence.from_bytes(raw, origin=f"test:{i}", media_type="application/pdf", normalize_with="none")
            )
            records = BytesIO()
            for n in range(1, 41):
                page = {
                    "source_blob": "sha256:" + hashlib.sha256(raw).hexdigest(),
                    "locator": f"page={n}",
                    "pages": 40,
                    "review": False,
                    "text": f"{text} sample {n}",
                }
                records.write(json.dumps(page).encode() + b"\n")
            records.seek(0)
            commit_rendition(source, registered["block_id"], records)
        source.index_build()
        source.push(ref.repository, tag=ref.tag, local=registry)
        return brain.declared_models(source)

    try:
        (tag,) = await asyncio.to_thread(publish)
        monkeypatch.setenv("VITRUVIO_SERVER_EMBEDDING_PROFILES", json.dumps({tag: profile}))
        for config in (
            BrainConfig(),
            BrainConfig(embedding={}),
            BrainConfig(embedding=profile, planner={"objective_lambda": 0.0}),
        ):
            request = SearchRequest(
                brain=ref,
                config=config.model_copy(update={"planner": {"objective_lambda": 0.0}}),
                memory_types=["semantic"],
                text="space exploration",
                mode="semantic",
                limit=3,
            )
            local = await asyncio.to_thread(source.search, **request.search_args())
            remote = (await query.search(request))["data"]
            assert remote["embedding"] == {"semantic": True, "declared": [tag], "effective": [tag]}, (
                local["plan"],
                remote["evidence"]["plan"],
            )
            expected = local["matches"]
            actual = remote["evidence"]["matches"]
            assert len(expected) >= 2
            assert [m["block_id"] for m in actual] == [m["block_id"] for m in expected]
            assert [m["score"] for m in actual] == pytest.approx([m["score"] for m in expected], abs=1e-5)
        source.session.close()
        source = brain.make_service(tmp_path / "source", ref, BrainConfig(embedding=profile))
        default = SearchRequest(brain=ref, text="orbital telescope", memory_types=["semantic"], limit=3)
        baseline = await asyncio.to_thread(source.search, **default.search_args())
        hosted = (await query.search(default))["data"]["evidence"]
        assert baseline["matches"]
        assert [m["block_id"] for m in hosted["matches"]] == [m["block_id"] for m in baseline["matches"]]
    finally:
        query.cache.close()
        source.session.close()


@pytest.mark.parametrize("tags", [[], ["other"], ["known", "other"]])
def test_no_implicit_profile_for_unknown_or_ambiguous_snapshot(tags, monkeypatch, tmp_path):
    from unittest.mock import Mock

    monkeypatch.setenv("VITRUVIO_SERVER_EMBEDDING_PROFILES", '{"known":{"text":{"provider":"hashing"}}}')
    monkeypatch.setattr(brain, "declared_models", lambda _: tags)
    original = object()
    installed = Mock(spec=brain.InstalledBrain, service=original)
    brain.select_query_model(installed, tmp_path, BrainRef(repository="example/parity", tag="v1"), BrainConfig())
    assert installed.service is original
