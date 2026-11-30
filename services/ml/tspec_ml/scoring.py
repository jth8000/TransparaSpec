"""Raw per-topic scores: cosine similarity between an item and each topic.

Each labelable topic's prompts are embedded once at startup and averaged
(prompt ensembling), in both spaces: the image model's, for frames, where
every phrasing goes through every image template ("a photo of {}."), and the
text model's, for caption, body and transcript. An item's score for a topic
is then a dot product of normalized vectors.

Texts are read in windows (`chunking`). A text's embedding is the
renormalized mean of its windows; the transcript also gets
`transcript_max`, each topic's best window, for a video that is about a
topic for only part of its length.

Frames are scored one by one and summarized two ways: `frames_mean` (the
topic is there throughout) and `frames_max` (it's in some frame). The frame
embeddings are stored, so other summaries, new prompts or a new policy can
be computed later without fetching the video again.

The topic matrices take a while to compute with real models (thousands of
prompts), so they can be cached on disk, keyed by the model, the prompts'
version and the versions of the libraries that ran the model.
"""

import hashlib
from pathlib import Path

import numpy as np

from .backends.base import Backends
from .limits import Deadline
from .taxonomy import Taxonomy

TEXT_MODALITIES = ("caption", "body", "transcript")


class FrameModelMismatch(Exception):
    """The frame embeddings came from another image model: re-extract."""


def _unit(v: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(v)
    return v / norm if norm > 0 else v


def _topic_matrix(embed, phrasings: list[list[str]]) -> np.ndarray:
    # One embedding call for every phrasing of every topic, then a mean per topic.
    flat = [p for group in phrasings for p in group]
    vectors = embed(flat)
    rows, start = [], 0
    for group in phrasings:
        rows.append(_unit(vectors[start : start + len(group)].mean(axis=0)))
        start += len(group)
    return np.array(rows)


def _cached(cache_dir: Path | None, key: str, compute) -> np.ndarray:
    if cache_dir is None:
        return compute()
    path = cache_dir / f"topics-{hashlib.sha256(key.encode()).hexdigest()[:16]}.npy"
    if path.exists():
        return np.load(path, allow_pickle=False)
    matrix = compute()
    cache_dir.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    with part.open("wb") as f:
        np.save(f, matrix, allow_pickle=False)
    part.replace(path)
    return matrix


def _round(scores: np.ndarray, slugs: list[str]) -> dict[str, float]:
    return {s: round(float(x), 6) for s, x in zip(slugs, scores, strict=True)}


class Scorer:
    def __init__(
        self,
        backends: Backends,
        taxonomy: Taxonomy,
        max_text_chars: int,
        cache_dir: Path | None = None,
    ):
        self.backends = backends
        # Texts are cut to this many code points first (see Settings).
        self.max_text_chars = max_text_chars
        topics = taxonomy.labelable()
        self.slugs = [t.slug for t in topics]
        image_prompts = [
            [template.format(p) for p in t.prompts for template in taxonomy.image_templates]
            for t in topics
        ]
        text_prompts = [list(t.prompts) for t in topics]
        # The slugs are in the key too: the matrix's rows are in their order.
        # So are the libraries' versions: an upgrade can change the embeddings
        # without changing a model id.
        key = taxonomy.version + "\0" + backends.stack + "\0" + ",".join(self.slugs)
        self.image_topics = _cached(
            cache_dir,
            f"image\0{backends.image.model_id}\0{key}",
            lambda: _topic_matrix(backends.image.embed_prompts, image_prompts),
        )
        self.text_topics = _cached(
            cache_dir,
            f"text\0{backends.text.model_id}\0{key}",
            lambda: _topic_matrix(backends.text.embed_prompts, text_prompts),
        )

    def score(
        self,
        texts: dict[str, str | None],
        frames: list[list[float]] | None,
        frames_model: str | None,
        deadline: Deadline,
    ) -> tuple[dict[str, dict[str, float]], dict[str, list[float]]]:
        raw, embeddings = {}, {}

        present = [(m, t[: self.max_text_chars]) for m, t in texts.items() if t and t.strip()]
        if present:
            chunk_sets = self.backends.text.embed_chunks([t for _, t in present], deadline)
            for (modality, _), chunks in zip(present, chunk_sets, strict=True):
                mean = _unit(chunks.mean(axis=0))
                raw[modality] = _round(self.text_topics @ mean, self.slugs)
                embeddings[modality] = [round(float(x), 6) for x in mean]
                if modality == "transcript":
                    best = (chunks @ self.text_topics.T).max(axis=0)
                    raw["transcript_max"] = _round(best, self.slugs)

        if frames:
            if frames_model != self.backends.image.model_id:
                raise FrameModelMismatch(
                    f"frames from {frames_model}, service uses {self.backends.image.model_id}"
                )
            f = np.asarray(frames, dtype=float)
            if f.ndim != 2 or f.shape[1] != self.image_topics.shape[1]:
                raise FrameModelMismatch("frame embeddings have the wrong shape")
            norms = np.linalg.norm(f, axis=1, keepdims=True)
            f = np.divide(f, norms, out=np.zeros_like(f), where=norms > 0)
            per_frame = f @ self.image_topics.T
            raw["frames_mean"] = _round(per_frame.mean(axis=0), self.slugs)
            raw["frames_max"] = _round(per_frame.max(axis=0), self.slugs)

        deadline.check("score")
        return raw, embeddings
