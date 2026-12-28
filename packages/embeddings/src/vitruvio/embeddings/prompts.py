"""How a question is told apart from a passage, for models trained to expect the difference.

A prompt changes the string that is embedded, so it moves every vector and its name goes in the model tag. The text
prompts are applied here and not by the runtime. That is what makes one model reached through Ollama, a gateway or
local weights give the same vectors: none of the three would add the same words by itself.

The wording is each publisher's own, to the character. A prompt that is nearly right costs quality without failing.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from vitruvio.embeddings.base import EmbedderUnavailableError, TextRole
from vitruvio.kernel import EmbedderSpec

RETRIEVAL_TASK = "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:"


@dataclass(frozen=True, slots=True)
class Prompt:
    """
    One way to state the role.

    Attributes:
        name (str): What the tag carries.
        query (str): Text before a question.
        document (str): Text before a passage.
        fields (Mapping[TextRole, Mapping[str, str]]): Request fields that state the role instead of text.
        provider (str | None): The only provider that understands those fields, when there is one.
    """

    name: str
    query: str = ""
    document: str = ""
    fields: Mapping[TextRole, Mapping[str, str]] = field(default_factory=dict)
    provider: str | None = None

    def apply(self, texts: Sequence[str], role: TextRole) -> list[str]:
        """The strings to embed."""
        prefix = self.query if role is TextRole.QUERY else self.document
        return [prefix + text for text in texts]


PROMPTS = {
    prompt.name: prompt
    for prompt in (
        Prompt("none"),
        Prompt("e5-qp", "query: ", "passage: "),
        Prompt("nomic-qp", "search_query: ", "search_document: "),
        Prompt("qwen3-retrieval-v1", RETRIEVAL_TASK),
        # The same words as Qwen3, and a space after them.
        Prompt("harrier-websearch", RETRIEVAL_TASK + " "),
        Prompt(
            "cohere-input-type",
            fields={
                TextRole.QUERY: {"input_type": "search_query"},
                TextRole.PASSAGE: {"input_type": "search_document"},
            },
            provider="cohere",
        ),
        Prompt(
            "jina-task",
            fields={TextRole.QUERY: {"task": "retrieval.query"}, TextRole.PASSAGE: {"task": "retrieval.passage"}},
            provider="openai-compatible",
        ),
    )
}


def prompt_of(spec: EmbedderSpec) -> Prompt | None:
    """
    The prompt a configuration asks for.

    Args:
        spec (EmbedderSpec): The configured model.

    Returns:
        Prompt | None: ``None`` when nothing was configured, which leaves a provider to do what it always did.

    Raises:
        EmbedderUnavailableError: If the provider has no way to send it.
    """
    if spec.prompt is not None:
        prompt = PROMPTS[spec.prompt]
        if prompt.provider not in {None, spec.provider}:
            raise EmbedderUnavailableError(f"the prompt {prompt.name!r} works only with provider {prompt.provider!r}")
        return prompt
    if spec.query_prefix is None and spec.document_prefix is None:
        return None
    query, document = spec.query_prefix or "", spec.document_prefix or ""
    digest = hashlib.sha256(json.dumps([query, document]).encode()).hexdigest()[:12]
    return Prompt(f"custom-{digest}", query, document)


__all__ = ["PROMPTS", "Prompt", "prompt_of"]
