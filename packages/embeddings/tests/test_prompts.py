"""How the role reaches each provider, and what the tag says about it."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from pydantic import ValidationError

from vitruvio.embeddings import EmbedderUnavailableError, TextRole, resolve
from vitruvio.embeddings.local_st import _load
from vitruvio.embeddings.prompts import PROMPTS
from vitruvio.kernel import EmbedderSpec
from vitruvio.kernel.config import PromptName


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Every request that would have been made, answered with one vector per input in the shape its endpoint uses."""
    import httpx

    requests: list[tuple[str, dict[str, Any]]] = []

    def post(url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float) -> httpx.Response:
        requests.append((url, json))
        if url.endswith("/v2/embed"):
            return httpx.Response(200, json={"embeddings": {"float": [[3.0, 4.0] for _ in json["texts"]]}})
        data = [{"index": n, "embedding": [3.0, 4.0]} for n in range(len(json["input"]))]
        return httpx.Response(200, json={"data": data})

    monkeypatch.setattr(httpx, "post", post)
    return requests


def test_every_name_a_configuration_accepts_is_defined() -> None:
    assert set(get_args(PromptName)) == set(PROMPTS)


@pytest.mark.parametrize(
    ("prompt", "question", "passage"),
    [
        ("none", "x", "x"),
        ("e5-qp", "query: x", "passage: x"),
        ("nomic-qp", "search_query: x", "search_document: x"),
        (
            "qwen3-retrieval-v1",
            "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:x",
            "x",
        ),
        (
            "harrier-websearch",
            "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: x",
            "x",
        ),
    ],
)
def test_a_text_prompt_is_added_to_what_is_sent(
    sent: list[tuple[str, dict[str, Any]]], prompt: PromptName, question: str, passage: str
) -> None:
    embedder = resolve(EmbedderSpec(provider="openai-compatible", model="a/b", dims=2, prompt=prompt))
    embedder.embed_text(["x"], role=TextRole.QUERY)
    embedder.embed_text(["x"], role=TextRole.PASSAGE)

    assert [body["input"] for _, body in sent] == [[question], [passage]]
    assert embedder.tag.prompts == prompt


def test_jina_receives_the_task_beside_unchanged_text(sent: list[tuple[str, dict[str, Any]]]) -> None:
    embedder = resolve(EmbedderSpec(provider="openai-compatible", model="jina/v5", dims=2, prompt="jina-task"))
    embedder.embed_text(["x"], role=TextRole.QUERY)
    embedder.embed_text(["x"])

    assert [(body["input"], body["task"]) for _, body in sent] == [
        (["x"], "retrieval.query"),
        (["x"], "retrieval.passage"),
    ]


def test_cohere_receives_the_role_at_its_native_endpoint(sent: list[tuple[str, dict[str, Any]]]) -> None:
    """The compatibility endpoint documents ``input_type`` as unsupported."""
    embedder = resolve(EmbedderSpec(provider="cohere", model="embed-v4.0", dims=2, prompt="cohere-input-type"))

    assert embedder.embed_text(["x", "y"], role=TextRole.QUERY) == [(0.6, 0.8), (0.6, 0.8)]
    assert sent == [
        (
            "https://api.cohere.ai/v2/embed",
            {
                "model": "embed-v4.0",
                "texts": ["x", "y"],
                "input_type": "search_query",
                "embedding_types": ["float"],
                "output_dimension": 2,
            },
        )
    ]


def test_a_cohere_model_with_one_width_is_not_asked_for_another(sent: list[tuple[str, dict[str, Any]]]) -> None:
    spec = EmbedderSpec(provider="cohere", model="embed-multilingual-v3.0", dims=2, prompt="cohere-input-type")
    resolve(spec).embed_text(["x"])

    assert "output_dimension" not in sent[0][1]


def test_nothing_changes_without_a_prompt(sent: list[tuple[str, dict[str, Any]]]) -> None:
    embedder = resolve(EmbedderSpec(provider="cohere", model="embed-v4.0", dims=2))
    embedder.embed_text(["x"], role=TextRole.QUERY)

    assert sent == [
        (
            "https://api.cohere.ai/compatibility/v1/embeddings",
            {"model": "embed-v4.0", "input": ["x"], "encoding_format": "float"},
        )
    ]
    assert embedder.tag.prompts == "none"


def test_a_prefix_no_name_describes_has_its_own_place_in_the_tag(sent: list[tuple[str, dict[str, Any]]]) -> None:
    def embedder(**prefixes: Any) -> Any:
        return resolve(EmbedderSpec(provider="openai-compatible", model="a/b", dims=2, **prefixes))

    embedder(query_prefix="ask: ").embed_text(["x"], role=TextRole.QUERY)

    assert sent[0][1]["input"] == ["ask: x"]
    tags = {embedder(query_prefix=q, document_prefix=d).tag.prompts for q, d in [("a", ""), ("", "a"), ("a", "a")]}
    assert len(tags) == 3


def test_a_prompt_and_a_prefix_together_are_refused() -> None:
    with pytest.raises(ValidationError, match="not both"):
        EmbedderSpec(provider="ollama", model="a/b", prompt="e5-qp", query_prefix="query: ")


def test_a_prompt_another_provider_understands_is_refused() -> None:
    with pytest.raises(EmbedderUnavailableError, match="cohere"):
        resolve(EmbedderSpec(provider="ollama", model="a/b", dims=2, prompt="cohere-input-type"))


def test_local_weights_and_a_gateway_share_a_tag_when_the_prompt_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[list[str], str]] = []

    class Model:
        def __init__(self, name: str, *, device: str | None) -> None: ...

        def get_sentence_embedding_dimension(self) -> int:
            return 2

        def encode(self, texts: list[str], *, prompt: str, batch_size: int) -> list[list[float]]:
            asked.append((texts, prompt))
            return [[3.0, 4.0] for _ in texts]

        encode_query = encode_document = encode

    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=Model))
    _load.cache_clear()
    try:
        spec: dict[str, Any] = {"model": "a/b", "model_id": "a/b", "revision": "r", "dims": 2, "prompt": "e5-qp"}
        local = resolve(EmbedderSpec(provider="local-st", **spec))
        gateway = resolve(EmbedderSpec(provider="openai-compatible", **spec))
        local.embed_text(["x"], role=TextRole.QUERY)
    finally:
        _load.cache_clear()

    assert local.tag == gateway.tag
    # An empty prompt, so that the model does not add its own as well.
    assert asked == [(["query: x"], "")]
