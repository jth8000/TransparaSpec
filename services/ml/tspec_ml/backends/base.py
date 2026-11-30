"""What the service needs from its models: the fakes (`fake.py`) and the real
ones (`real.py`, M2).

Embeddings are L2-normalized rows, so a dot product is a cosine similarity.
An image embedder also embeds text prompts *into the image space* (SigLIP
has a text tower for this); a text embedder embeds both prompts and content
into its own space.

A `model_id` names the weights and how they're used (`real.py`'s adapter
tag), so embeddings with different ids are never compared.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

from ..limits import Deadline


@dataclass
class TranscriptResult:
    text: str
    language: str | None


class ImageEmbedder(Protocol):
    model_id: str
    dim: int

    def embed_images(self, pngs: list[bytes]) -> np.ndarray: ...

    def embed_prompts(self, texts: list[str]) -> np.ndarray: ...


class TextEmbedder(Protocol):
    model_id: str
    dim: int

    def embed_prompts(self, texts: list[str]) -> np.ndarray: ...

    # Each text as windows (`chunking.windows`), one row per window, so a
    # long text is read whole. Checks the deadline between batches.
    def embed_chunks(self, texts: list[str], deadline: Deadline) -> list[np.ndarray]: ...


class Transcriber(Protocol):
    model_id: str

    # Must return or raise DeadlineExceeded before the deadline passes.
    def transcribe(self, wav: Path, deadline: Deadline) -> TranscriptResult: ...


@dataclass
class Backends:
    image: ImageEmbedder
    text: TextEmbedder
    transcriber: Transcriber
    # The versions of the libraries that run the models (`real.stack()`):
    # part of the topic-matrix cache key, since an upgrade can move
    # embeddings without changing a model id.
    stack: str = "fake"

    def versions(self) -> dict[str, str]:
        return {
            "image": self.image.model_id,
            "text": self.text.model_id,
            "transcriber": self.transcriber.model_id,
        }
