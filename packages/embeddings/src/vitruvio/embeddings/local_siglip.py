"""SigLIP 2 through Transformers: pictures and short texts in one space, loaded once per process."""

from __future__ import annotations

import math
from collections.abc import Sequence
from functools import lru_cache
from importlib import import_module
from importlib.util import find_spec
from io import BytesIO
from typing import Any

from vitruvio.embeddings.base import EmbedderUnavailableError, ImageInput, Modality, TextRole, Vector, _normalize
from vitruvio.embeddings.tag import UNPINNED, ModelTag
from vitruvio.kernel import EmbedderSpec

MAX_TOKENS = 64
"""The text length the model was trained on. It expects every text padded to it."""

MAX_PIXELS = 50_000_000
"""A picture over this is refused from its header. The model reads a few hundred pixels a side, and a small file can
declare a picture that takes gigabytes to decode."""

FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF")
"""What Pillow may read. It goes by the content of a file, and some of its other readers start a program."""

MATCH_PROBABILITY = 1e-4
"""How likely the model must find a match for it to count. Matching captions are rarely under it, and unrelated pictures
seldom over it."""

KNOWN_DIMENSIONS = {
    "google/siglip2-base-patch16-224": 768,
    "google/siglip2-base-patch16-256": 768,
    "google/siglip2-base-patch16-384": 768,
    "google/siglip2-large-patch16-256": 1024,
    "google/siglip2-so400m-patch14-384": 1152,
}


@lru_cache(maxsize=2)
def _load(model: str, revision: str | None, device: str | None) -> tuple[Any, Any, str]:
    try:
        torch, transformers = import_module("torch"), import_module("transformers")
        import_module("PIL.Image")
    except ImportError as error:
        raise EmbedderUnavailableError(
            "local-siglip needs transformers and pillow; install vitruvio[vision]"
        ) from error
    place = device or ("cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu")
    try:
        network = transformers.AutoModel.from_pretrained(model, revision=revision, dtype=torch.float32)
        processor = transformers.AutoProcessor.from_pretrained(model, revision=revision)
    except Exception as error:
        raise EmbedderUnavailableError(f"local-siglip could not load {model!r}: {error}") from error
    if not all(hasattr(network, name) for name in ("get_image_features", "get_text_features", "logit_bias")):
        raise EmbedderUnavailableError(f"local-siglip cannot use {model!r}, which is not a SigLIP model")
    return network.to(place).eval(), processor, place


class SiglipEmbedder:
    """A local model that puts a picture and a text describing it close together."""

    def __init__(self, spec: EmbedderSpec) -> None:
        """
        The weights are loaded by the first request and not here, because a brain is opened far more often than its
        pictures are searched.

        Raises:
            EmbedderUnavailableError: If the width is unknown. The model tag has to carry it.
        """
        self.spec = spec
        self.name = spec.runtime_model or spec.model
        width = spec.dims or KNOWN_DIMENSIONS.get(spec.model)
        if width is None:
            raise EmbedderUnavailableError(f"set dims for {spec.model!r} in [embedding.vision]")
        self._dimensions = width

    @property
    def tag(self) -> ModelTag:
        """Where these vectors land. Lowercasing is in it: in Spanish it decides one first result in six."""
        owner, separator, model = (self.spec.model_id or self.spec.model).partition("/")
        if not separator:
            owner, model = "google", owner
        return ModelTag(
            provider=owner,
            model=model,
            revision=self.spec.revision or UNPINNED,
            dimensions=self._dimensions,
            preprocess=f"lower{MAX_TOKENS}",
        )

    @property
    def dimensions(self) -> int:
        """Vector width."""
        return self._dimensions

    @property
    def modalities(self) -> frozenset[Modality]:
        """Both. The text tower is for looking for pictures: it was trained on captions, and ranks passages poorly."""
        return frozenset({Modality.TEXT, Modality.IMAGE})

    @property
    def available(self) -> bool:
        """Whether the packages are installed. The weights are only known to be usable once loaded."""
        return all(find_spec(name) is not None for name in ("torch", "transformers", "PIL"))

    @property
    def precision(self) -> str:
        """Always full precision, whatever the device."""
        return "f32"

    @property
    def relevance_floor(self) -> float:
        """The cosine at which the model itself puts the chance of a match at :data:`MATCH_PROBABILITY`."""
        network, _, _ = self._loaded()
        logit = math.log(MATCH_PROBABILITY / (1 - MATCH_PROBABILITY))
        return (logit - float(network.logit_bias)) / math.exp(float(network.logit_scale))

    def _loaded(self) -> tuple[Any, Any, str]:
        return _load(self.name, self.spec.revision, self.spec.device)

    def embed_text(self, texts: Sequence[str], *, role: TextRole = TextRole.PASSAGE) -> list[Vector]:
        """Embed texts to compare with pictures. The role changes nothing."""
        if not texts:
            return []
        _, processor, _ = self._loaded()
        inputs = processor(
            text=[text.lower() for text in texts],
            padding="max_length",
            max_length=MAX_TOKENS,
            truncation=True,
            return_tensors="pt",
        )
        return self._vectors("get_text_features", inputs)

    def embed_images(self, images: Sequence[ImageInput]) -> list[Vector]:
        """
        Embed pictures, positionally aligned with the input.

        Raises:
            ValueError: If a picture cannot be decoded or is too large.
        """
        if not images:
            return []
        _, processor, _ = self._loaded()
        # One at a time, because the processor shrinks them: a batch at full size can take gigabytes.
        small = [processor(images=[self._decoded(image)], return_tensors="pt") for image in images]
        joined = import_module("torch").cat([one["pixel_values"] for one in small])
        return self._vectors("get_image_features", {"pixel_values": joined})

    @staticmethod
    def _decoded(image: ImageInput) -> Any:
        from PIL import Image, ImageOps, UnidentifiedImageError

        try:
            with Image.open(BytesIO(image.data), formats=FORMATS) as opened:
                if opened.width * opened.height > MAX_PIXELS:
                    raise ValueError(f"the picture is {opened.width}x{opened.height}, over {MAX_PIXELS} pixels")
                return ImageOps.exif_transpose(opened).convert("RGB")
        except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as error:
            raise ValueError(f"not a readable picture: {error}") from error

    def _vectors(self, method: str, inputs: Any) -> list[Vector]:
        torch = import_module("torch")
        network, _, place = self._loaded()
        with torch.no_grad():
            produced = getattr(network, method)(**{name: value.to(place) for name, value in inputs.items()})
        # A tensor in Transformers 4, and an output object that holds it in 5.
        rows = getattr(produced, "pooler_output", produced).float().cpu().tolist()
        if any(len(row) != self._dimensions for row in rows):
            raise EmbedderUnavailableError(
                f"{self.name!r} gives {len(rows[0])}-wide vectors and the model tag says {self._dimensions}"
            )
        return [_normalize(row) for row in rows]


__all__ = ["SiglipEmbedder"]
