"""The real models, loaded from the pinned files `make ml-models` fetched.

* Transcriber: faster-whisper (CTranslate2, int8 on the CPU).
* Image embedder: SigLIP; its text tower embeds the topic prompts.
* Text embedder: multilingual-e5, which reads at most 512 tokens, so texts
  are embedded in windows (`chunking`).

Imported only when `TSPEC_ML_BACKEND=real`: torch and transformers are in
the `models` dependency group, which tests and CI don't install.

Loading is local and offline: the Hub client is switched off before
transformers is imported, every load passes `local_files_only=True`, weights
must be safetensors (`use_safetensors=True`), and a repo's own code is never
run (`trust_remote_code=False`). `models.require` has already checked that
the pinned files are there.

Each model's tag in `ADAPTERS` is part of its id. Bump a model's tag
whenever its outputs change while its weights don't: how it's used (prefixes,
pooling, windows, image handling), or an upgrade of the libraries that run it
(torch, transformers, tokenizers, Pillow, CTranslate2...). Then outputs made
the old way are never compared with new ones: frames with another id are
refused (`FrameModelMismatch`), and Phoenix re-extracts. The golden test
(`tests/models/test_golden.py`) is what notices an upgrade that moved them,
and names the models whose tags to bump.

The tags are per model because the models' outputs cost very different
amounts to redo. New frame embeddings mean fetching and decoding every video
again; text embeddings are re-scored from stored text. A change that moves
only transcripts or text embeddings leaves SigLIP's id, and the stored
frames, alone.

`stack()` names those libraries' versions. It keys the topic-matrix cache,
so an upgrade never reuses prompt embeddings the old code computed.
"""

import io
import os
import wave
from importlib.metadata import version
from pathlib import Path

import numpy as np

from .. import chunking, models
from ..config import Settings
from ..limits import Deadline
from ..media.ffmpeg import usable_cpus
from .base import Backends, TranscriptResult

# Bump one when that model's outputs change (see above).
ADAPTERS = {"transcriber": "a1", "image": "a1", "text": "a1"}

# e5 was trained with a "query: " or "passage: " prefix on every input. Its
# model card pairs them for retrieval, and advises "query: " on both sides for
# anything else, embeddings used as features included. Topic scoring, and M4's
# calibration on top of it, is that: on the test captions, "query: " on both
# sides ranked as well or better on every measure (top-1 18 vs 17 of 32,
# top-5 29 vs 28, mean rank 2.8 vs 3.7).
PREFIX = "query: "
E5_MAX_TOKENS = 512
E5_BATCH = 16
SIGLIP_TEXT_TOKENS = 64  # SigLIP's text tower was trained on exactly 64, padded
PROMPT_BATCH = 64
WHISPER_RATE = 16_000


def model_id(model: models.Model, role: str) -> str:
    return f"{model.repo}@{model.revision[:12]}+{ADAPTERS[role]}"


def read_wav(path: Path) -> np.ndarray:
    """The samples of a 16 kHz mono 16-bit WAV, as Whisper takes them.

    `ffmpeg.extract_audio` wrote it, under prlimit. Reading PCM here, rather
    than handing faster-whisper a path, keeps libav (which it would decode
    with, in this process, without limits) away from media altogether.
    """
    with wave.open(str(path)) as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, WHISPER_RATE):
            raise ValueError("expected 16 kHz mono 16-bit PCM")
        frames = w.readframes(w.getnframes())
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0


def _unit(rows: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(rows, axis=1, keepdims=True)
    return np.divide(rows, norms, out=np.zeros_like(rows), where=norms > 0)


class WhisperTranscriber:
    def __init__(self, path: Path, model: models.Model, threads: int):
        from faster_whisper import WhisperModel

        self.model_id = model_id(model, "transcriber")
        self._model = WhisperModel(
            str(path), device="cpu", compute_type="int8", cpu_threads=threads
        )

    def transcribe(self, wav: Path, deadline: Deadline) -> TranscriptResult:
        deadline.check("transcribe")
        # Greedy decoding: about twice as fast as beam search, and topic
        # scores don't need every word right. Voice-activity detection and no
        # conditioning on earlier text cut Whisper's invented text over music
        # and silence (and its loops).
        segments, info = self._model.transcribe(
            read_wav(wav), beam_size=1, vad_filter=True, condition_on_previous_text=False
        )
        # Segments are decoded lazily, one window at a time: check before each.
        # A window in progress can't be stopped, so the deadline can be passed
        # by at most one window's decoding.
        texts = []
        it = iter(segments)
        while True:
            deadline.check("transcribe")
            segment = next(it, None)
            if segment is None:
                break
            if text := segment.text.strip():
                texts.append(text)
        text = " ".join(texts)
        return TranscriptResult(text=text, language=info.language if text else None)


class SiglipImageEmbedder:
    def __init__(self, path: Path, model: models.Model):
        import torch
        from transformers import AutoProcessor, SiglipModel

        self._torch = torch
        self.model_id = model_id(model, "image")
        self._model = SiglipModel.from_pretrained(
            path, use_safetensors=True, local_files_only=True, trust_remote_code=False
        ).eval()
        # The PIL backend: the same resizing SigLIP's own processor does,
        # without torchvision.
        self._processor = AutoProcessor.from_pretrained(path, local_files_only=True, backend="pil")
        self.dim = int(self._model.config.vision_config.hidden_size)

    def embed_images(self, pngs: list[bytes]) -> np.ndarray:
        from PIL import Image

        # Resized to 224x224 as SigLIP was trained: vertical video is
        # squashed, not cropped, so nothing at the top or bottom is lost.
        images = [Image.open(io.BytesIO(png)).convert("RGB") for png in pngs]
        with self._torch.inference_mode():
            inputs = self._processor(images=images, return_tensors="pt")
            out = self._model.get_image_features(**inputs).pooler_output
        return _unit(out.numpy().astype(np.float64))

    def embed_prompts(self, texts: list[str]) -> np.ndarray:
        rows = []
        with self._torch.inference_mode():
            for start in range(0, len(texts), PROMPT_BATCH):
                inputs = self._processor(
                    text=texts[start : start + PROMPT_BATCH],
                    padding="max_length",
                    max_length=SIGLIP_TEXT_TOKENS,
                    truncation=True,
                    return_tensors="pt",
                )
                rows.append(self._model.get_text_features(**inputs).pooler_output.numpy())
        return _unit(np.concatenate(rows).astype(np.float64))


class E5TextEmbedder:
    def __init__(self, path: Path, model: models.Model):
        import torch
        from transformers import AutoModel, AutoTokenizer

        self._torch = torch
        self.model_id = model_id(model, "text")
        self._tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
        self._model = AutoModel.from_pretrained(
            path, use_safetensors=True, local_files_only=True, trust_remote_code=False
        ).eval()
        self.dim = int(self._model.config.hidden_size)
        tok = self._tokenizer
        self._start, self._end, self._pad = tok.cls_token_id, tok.sep_token_id, tok.pad_token_id
        # Tokenized apart from the text it goes before. That gives the same ids
        # as tokenizing the two together, since the tokenizer drops the
        # trailing space (`test_the_prefix_tokenizes_as_it_would_with_the_text`).
        self._prefix = tok(PREFIX, add_special_tokens=False)["input_ids"]
        if len(self._prefix) + chunking.WINDOW + 2 > E5_MAX_TOKENS:
            raise ValueError("a window and its prefix don't fit in e5's 512 tokens")

    def _ids(self, text: str) -> list[int]:
        return self._tokenizer(text, add_special_tokens=False)["input_ids"]

    def _embed(self, sequences: list[list[int]]) -> np.ndarray:
        # Mean pooling over the real tokens, as e5 was trained.
        torch = self._torch
        width = max(len(s) for s in sequences)
        ids = torch.full((len(sequences), width), self._pad, dtype=torch.long)
        mask = torch.zeros((len(sequences), width), dtype=torch.long)
        for i, s in enumerate(sequences):
            ids[i, : len(s)] = torch.tensor(s)
            mask[i, : len(s)] = 1
        with torch.inference_mode():
            hidden = self._model(input_ids=ids, attention_mask=mask).last_hidden_state
            weights = mask.unsqueeze(-1).to(hidden.dtype)
            pooled = (hidden * weights).sum(dim=1) / weights.sum(dim=1).clamp(min=1)
        return _unit(pooled.numpy().astype(np.float64))

    def embed_prompts(self, texts: list[str]) -> np.ndarray:
        # Prompts are short; one sequence each.
        sequences = [
            [self._start, *self._ids(PREFIX + t)[: E5_MAX_TOKENS - 2], self._end] for t in texts
        ]
        return np.concatenate(
            [
                self._embed(sequences[start : start + PROMPT_BATCH])
                for start in range(0, len(sequences), PROMPT_BATCH)
            ]
        )

    def embed_chunks(self, texts: list[str], deadline: Deadline) -> list[np.ndarray]:
        sequences, counts = [], []
        for text in texts:
            parts = chunking.windows(self._ids(text)) or [[]]
            counts.append(len(parts))
            sequences += [[self._start, *self._prefix, *w, self._end] for w in parts]
        rows = []
        for start in range(0, len(sequences), E5_BATCH):
            deadline.check("score")
            rows.append(self._embed(sequences[start : start + E5_BATCH]))
        flat = np.concatenate(rows)
        out, start = [], 0
        for n in counts:
            out.append(flat[start : start + n])
            start += n
        return out


# The libraries whose code turns the pinned files into embeddings and
# transcripts. A new version of any of them can move the outputs without
# changing a model id (see ADAPTERS).
STACK = (
    "torch", "transformers", "tokenizers", "sentencepiece", "safetensors", "pillow",
    "numpy", "ctranslate2", "faster-whisper", "onnxruntime",
)  # fmt: skip


def stack() -> str:
    return ";".join(f"{name}=={version(name)}" for name in STACK)


def load(settings: Settings) -> Backends:
    # Before transformers or huggingface_hub is imported: they read these once.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    # ffmpeg is started with fork+exec, which makes the tokenizers library
    # warn about its thread pool. One request at a time needs no parallel
    # tokenizing.
    os.environ["TOKENIZERS_PARALLELISM"] = "false"

    import torch
    import transformers

    transformers.logging.set_verbosity_error()
    transformers.logging.disable_progress_bar()
    threads = settings.threads or usable_cpus()
    torch.set_num_threads(threads)

    manifest = models.load_manifest()
    whisper, siglip, e5 = (manifest[n] for n in (settings.whisper, "siglip", "e5"))
    root = settings.model_dir
    return Backends(
        image=SiglipImageEmbedder(models.require(siglip, root), siglip),
        text=E5TextEmbedder(models.require(e5, root), e5),
        transcriber=WhisperTranscriber(models.require(whisper, root), whisper, threads),
        stack=stack(),
    )
