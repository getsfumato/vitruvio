"""Models worth suggesting, with the settings each one needs to rank well.

A model is more than its name: the width goes in the tag, and many retrieval models rank worse without the prompt they
were trained on. Both are easy to leave out and neither fails, so they are written here once beside the name.

Suggestions only. Any model a provider serves can still be configured by hand.
"""

from __future__ import annotations

from dataclasses import dataclass

from vitruvio.kernel import EmbedderSpec
from vitruvio.kernel.config import PromptName


@dataclass(frozen=True, slots=True)
class SuggestedModel:
    """
    One model, and how to configure it.

    Attributes:
        provider (str): Registry key.
        model (str): The model within that provider.
        dims (int): Vector width.
        note (str): What a person choosing between them needs to know.
        model_id (str | None): The published identity, when the provider calls the model something else. It is what lets
            the same model be reached through another runtime without a new index.
        prompt (PromptName | None): How the model is told a question from a passage.
    """

    provider: str
    model: str
    dims: int
    note: str
    model_id: str | None = None
    prompt: PromptName | None = None

    def spec(self) -> EmbedderSpec:
        """The configuration this suggestion stands for."""
        return EmbedderSpec(
            provider=self.provider, model=self.model, model_id=self.model_id, dims=self.dims, prompt=self.prompt
        )


QWEN = "Qwen/Qwen3-Embedding-0.6B"
BGE = "BAAI/bge-m3"
E5 = "intfloat/multilingual-e5-base"

TEXT_MODELS = (
    SuggestedModel("hashing", "bow", 256, "Matches the words themselves. No download."),
    SuggestedModel("ollama", "bge-m3", 1024, "Many languages. A good first choice.", BGE, "none"),
    SuggestedModel("ollama", "qwen3-embedding:0.6b", 1024, "Many languages, small.", QWEN, "qwen3-retrieval-v1"),
    SuggestedModel("ollama", "nomic-embed-text", 768, "Mostly English.", "nomic-ai/nomic-embed-text-v1.5", "nomic-qp"),
    SuggestedModel("local-st", BGE, 1024, "Many languages. A good first choice.", BGE, "none"),
    SuggestedModel("local-st", E5, 768, "Many languages, smaller.", E5, "e5-qp"),
    SuggestedModel("local-st", QWEN, 1024, "Many languages, small.", QWEN, "qwen3-retrieval-v1"),
    SuggestedModel("openai", "text-embedding-3-small", 1536, "The smaller of the two."),
    SuggestedModel("openai", "text-embedding-3-large", 3072, "Larger vectors, larger index."),
    SuggestedModel("openrouter", "openai/text-embedding-3-small", 1536, "OpenAI's small model."),
    SuggestedModel("openrouter", "openai/text-embedding-3-large", 3072, "OpenAI's large model."),
    SuggestedModel("cohere", "embed-v4.0", 1536, "Many languages.", prompt="cohere-input-type"),
    SuggestedModel("cohere", "embed-multilingual-v3.0", 1024, "Many languages.", prompt="cohere-input-type"),
    SuggestedModel("voyage", "voyage-3.5", 1024, "Many languages."),
)
"""Text models, in the order to offer them. The first of a provider is its default."""

IMAGE_MODELS = (
    SuggestedModel("local-siglip", "google/siglip2-base-patch16-224", 768, "The smallest. A good first choice."),
    SuggestedModel("local-siglip", "google/siglip2-base-patch16-384", 768, "Reads more detail, and is slower."),
    SuggestedModel("local-siglip", "google/siglip2-large-patch16-256", 1024, "Larger, and slower."),
    SuggestedModel("local-siglip", "google/siglip2-so400m-patch14-384", 1152, "The largest, and the slowest."),
)
"""Picture models. SigLIP is the only family this build runs."""


def suggested(provider: str) -> tuple[SuggestedModel, ...]:
    """The models to offer for one provider, best first."""
    return tuple(item for item in (*TEXT_MODELS, *IMAGE_MODELS) if item.provider == provider)


__all__ = ["IMAGE_MODELS", "TEXT_MODELS", "SuggestedModel", "suggested"]
